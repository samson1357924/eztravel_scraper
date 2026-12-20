# -*- coding: utf-8 -*-
"""共用通知 adapter：LINE／Email／Telegram 三管道的結構化發送。

設計約束：
- 本模組獨立於爬蟲與排程器：不依賴 scraper／run_schedule 模組，
  也不自行載入設定檔；設定來源由呼叫端以 cfg_provider 可呼叫物件注入
  （回傳設定物件或 None），故頂層匯入不讀檔、零副作用。
- 每個管道獨立運作：佔位符（YOUR_／RECEIVER_ 開頭）視為 disabled，
  非字串設定值轉型失敗僅使該管道 failed，不影響其他管道；
  例外只記錄類別名，不記錄例外訊息原文。
- cfg_provider 於首查（LINE 管道前）與每之後的管道前重新呼叫；
  任一次回傳 None（或拋例外）即停止後續管道，已送達管道的結果保留。
- HTTP 錯誤回應內文預設（``http_error_detail='status'``）完全不讀取、
  不寫入錯誤訊息，只保留狀態碼：已知憑證雖能脫敏，未知伺服器原文仍
  可能含敏感片段，且錯誤訊息可能經呼叫端 sink 寫入持久 log，故預設
  不碰 ``resp.text``／脫敏器。只有呼叫端明確 opt-in
  ``http_error_detail='masked_body'`` 時，錯誤內文才經 ``sanitize_util``
  的單一脫敏實作（``sanitize_truncated``）處理，本模組不另訂任何遮蔽
  規則。config 可能在請求進行中被就地原子輪替（TOCTOU），故請求前先以
  ``_snapshot_secrets`` 快照 cfg 的機密欄位（``SECRET_KEYS``）：每欄位
  只做一次 ``getattr`` 與一次 ``str.strip(str(raw or ''))`` materialize
  （unbound base-class strip 強制 plain ``str``，不信任被覆寫的
  ``strip``／``__format__``），存入不可變的 plain ``str``，送出憑證一律
  「由快照派生」、之後不再對快照重複 materialize（有狀態 ``__str__`` 只呼叫一次，送出值與遮罩值
  必然同源）；錯誤訊息組裝時以快照為 config、當下最新 cfg 為
  extra_configs，做「單一 pass、最長優先」聯集脫敏後壓成單行（避免分次
  脫敏時短前綴先被遮，讓另一份 cfg 的長機密被樣式規則吃掉一半）。
  快照的例外採跨管道隔離：本管道 own 欄位在 ``getattr`` 或 materialize
  階段失敗（KeyboardInterrupt／GeneratorExit 除外）原樣向上拋，歸入
  該管道的「設定值轉型失敗」；其餘 auxiliary（僅供遮罩）欄位失敗只以
  空字串佔位並繼續快照（own 欄位可能排在其後），避免無關管道的壞欄位
  連累本管道送出。Email 管道亦同樣先以 ``_snapshot_secrets_impl`` 快照
  own 欄位一次，登入／From／To 派生值與 header 檢查（unstripped 原值＋
  stripped 派生值）全部由該次快照派生，不再對 cfg 二次讀取。HTTP 狀態碼保留、body 長度上限不變。此路徑不依賴
  ``sanitize_util`` 的全域 config 來源，故 provider cfg 與全域來源不一
  致時仍以 provider 快照精確遮蔽。

回傳 NotificationResult：line／email／telegram 各為
``'sent'``／``'failed'``／``'disabled'``，另有 any_sent、
config_unavailable（首查即 None）、stopped_early（中途 None 或 send_gate
阻擋而停止後續）、error_types（管道 → 例外類別名）、provider_error_types（cfg_provider
例外類別名，依發生順序）、http_statuses（管道 → 實際收到的 HTTP 狀態碼，
僅在確實取得 HTTP 回應時有項目，見 ``send_notification`` 說明）與 messages
（(level, text) 列表，由呼叫端決定以 print／logger 呈現，或經 message_sink 即時回呼）。
scraper wrapper 若無法取得此結果，會以 adapter_error_type 記錄經 one_line 攤平／有界的
Python 例外類別名（adapter 回傳無效值時亦可能為回傳值的任意型別名；未脫敏，應視為
不可信），並以 delivery_unknown=True 明確表示無法確認送達狀態；一般 adapter 結果兩者維持預設值。
"""

import re
import smtplib
import ssl
import types
from dataclasses import dataclass
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, getaddresses

from sanitize_util import SECRET_KEYS, one_line, sanitize_truncated

SENT = 'sent'
FAILED = 'failed'
DISABLED = 'disabled'
# HTTP 錯誤詳情模式：'status'（預設）只保留狀態碼、不讀回應內文；
# 'masked_body' 僅供互動診斷明確 opt-in，錯誤內文經脫敏後才寫入訊息。
HTTP_ERROR_DETAIL_STATUS = 'status'
HTTP_ERROR_DETAIL_MASKED_BODY = 'masked_body'
# 內部哨兵：send_gate 在不可逆送出點前阻擋（權限/版本失效）。
# 不代表該管道失敗，而是「未嘗試」：呼叫端應停止後續管道並保留已送達結果。
_BLOCKED = object()

# 便宜機票通知的既有 Email 主旨（scraper 相容路徑預設值）
DEFAULT_SUBJECT = '【便宜機票通知】易遊網爬蟲結果'


@dataclass(frozen=True)
class RichMessage:
    """Optional prevalidated alternatives to a fare alert's plain text."""

    line_flex: dict | None = None
    telegram_text: str | None = None
    telegram_entities: list | None = None
    email_html: str | None = None


class NotificationResult:
    """結構化發送結果：每管道狀態 + any_sent 與可供呼叫端呈現的訊息。

    管道狀態 ``disabled`` 代表「未設定」或「因 stopped_early 而未嘗試」；
    呼叫端若需區分兩者，必須自行檢查 stopped_early。any_sent 為唯讀屬性，
    由 line／email／telegram 三個狀態即時推導（非快取欄位）。
    http_statuses 為管道 → 實際收到的 HTTP 狀態碼：僅當 LINE／Telegram
    的 _http_post 確實回傳回應、且其 status_code 為 plain int 時才有項目
    （成功 200、HTTP 錯誤、Telegram 200 但 ok 非布林真值／非 dict／無法解析皆
    記錄）；狀態碼非 plain int 時該管道直接失敗且無項目，未設定、
    send_gate 阻擋、provider 停止、POST 例外時亦無項目，Email 管道永不記錄。
    scraper wrapper 無法取得有效 adapter 結果時，adapter_error_type 為經 one_line
    攤平／有界的 Python 例外類別名（adapter 回傳無效值時亦可能為回傳值的任意型別名；
    未脫敏，應視為不可信），且 delivery_unknown 為 True；一般結果預設為 None／False。
    error_types、provider_error_types 與 adapter_error_type 都可能含任意 Python 例外類別名，
    adapter_error_type 也可能含任意無效回傳型別名；one_line 只攤平／限制長度，不會脫敏或映射至封閉集合。
    ``messages`` 是完整互動診斷，不是可安全持久化的格式：在
    ``http_error_detail='masked_body'`` 下，已知憑證雖會遮蔽，未知
    provider／上游文字仍可能保留。持久化時建議只 allowlist 固定網域的管道狀態
    （``sent``／``failed``／``disabled``）、布林欄位（``any_sent``、
    ``config_unavailable``、``stopped_early``、``delivery_unknown``），以及
    ``http_statuses`` 中經驗證的 HTTP 狀態整數；呼叫端仍應按需求驗證值。明確排除
    ``messages``、``error_types``、
    ``provider_error_types`` 與 ``adapter_error_type``，不得宣稱這些欄位可安全持久化。
    若需保存錯誤類別，請映射至應用程式自有的封閉集合。
    """

    __slots__ = (
        'line', 'email', 'telegram',
        'config_unavailable', 'stopped_early', 'error_types',
        'provider_error_types', 'messages', '_message_sink', 'http_statuses',
        'adapter_error_type', 'delivery_unknown', '_event_sink',
    )

    def __init__(self):
        self.line = DISABLED
        self.email = DISABLED
        self.telegram = DISABLED
        self.config_unavailable = False
        self.stopped_early = False
        self.error_types = {}
        self.provider_error_types = []
        self.messages = []
        self._message_sink = None
        self.http_statuses = {}
        self.adapter_error_type = None
        self.delivery_unknown = False
        self._event_sink = None

    @property
    def any_sent(self):
        """是否至少一個管道送達（唯讀，由三個管道狀態推導）。"""
        return SENT in (self.line, self.email, self.telegram)

    def to_dict(self):
        """轉為純 dict；容器欄位回傳副本，外部改動不影響結果物件。

        ``messages``（亦即序列化結果的 ``messages`` 欄位）是完整互動診斷，
        不是可安全持久化的格式；masked_body 可能留下未知 provider／上游文字，
        即使已知憑證會遮蔽，也不可原樣持久化或分享。持久化時建議只 allowlist
        固定網域的管道狀態（``sent``／``failed``／``disabled``）、布林欄位
        （``any_sent``、``config_unavailable``、``stopped_early``、
        ``delivery_unknown``），以及 ``http_statuses`` 中經驗證的 HTTP 狀態整數；
        呼叫端仍應按需求驗證值。明確排除 ``messages``、
        ``error_types``、``provider_error_types`` 與 ``adapter_error_type``：這三個
        錯誤類別欄位可能來自任意 Python 例外類別名（無效 adapter 回傳時，
        ``adapter_error_type`` 也可能是任意回傳型別名）。``one_line`` 只攤平／限制長度，
        不會脫敏或映射至封閉集合，因此必須視為不可信。若需保存錯誤類別，請映射至
        應用程式自有的封閉集合。直接 adapter 呼叫端需使用
        ``http_error_detail='status'``，scraper wrapper 則將
        ``EZTRAVEL_NOTIFY_HTTP_DETAIL`` 精確設為 ``'status'``；status-only 只會讓
        通知診斷省略 HTTP 回應內文，不會清理這些錯誤類別欄位，也不會清理無關的
        stdout／log 資料。
        """
        return {
            'line': self.line,
            'email': self.email,
            'telegram': self.telegram,
            'any_sent': self.any_sent,
            'config_unavailable': self.config_unavailable,
            'stopped_early': self.stopped_early,
            'adapter_error_type': self.adapter_error_type,
            'delivery_unknown': self.delivery_unknown,
            'provider_error_types': list(self.provider_error_types),
            'error_types': dict(self.error_types),
            'messages': list(self.messages),
            'http_statuses': dict(self.http_statuses),
        }

    def __repr__(self):
        return (
            f'NotificationResult(line={self.line!r}, email={self.email!r}, '
            f'telegram={self.telegram!r}, any_sent={self.any_sent!r}, '
            f'config_unavailable={self.config_unavailable!r}, '
            f'stopped_early={self.stopped_early!r})'
        )


def _emit(result, level, message, *, event=None):
    """記錄一則訊息並即時通知 message_sink（若有）。

    messages 一律保留完整紀錄；event_sink 只接收明確提供的結構化 allowlist
    metadata，message_sink 仍接收原始診斷。兩種 sink 的一般例外皆吞掉，
    KeyboardInterrupt／GeneratorExit 維持向外傳播。
    """
    result.messages.append((level, message))
    _emit_event(result, level, event)
    sink = getattr(result, '_message_sink', None)
    if sink is None:
        return
    try:
        sink(level, message)
    except (KeyboardInterrupt, GeneratorExit):
        raise
    except BaseException:
        pass


def _emit_event(result, level, event):
    """Send fixed structured metadata to an optional observer, never diagnostic text."""
    sink = getattr(result, '_event_sink', None)
    if sink is None or event is None:
        return
    safe_event = dict(event)
    if 'http_status' in safe_event:
        status = safe_event['http_status']
        if type(status) is not int or not 100 <= status <= 599:
            safe_event.pop('http_status')
    if 'accepted' in safe_event or 'refused' in safe_event:
        accepted = safe_event.get('accepted')
        refused = safe_event.get('refused')
        if (type(accepted) is not int or type(refused) is not int
                or not 0 <= accepted <= 10000 or not 0 <= refused <= 10000):
            safe_event.pop('accepted', None)
            safe_event.pop('refused', None)
    try:
        sink(level, safe_event)
    except (KeyboardInterrupt, GeneratorExit):
        raise
    except BaseException:
        pass


def _cfg_text(cfg, attr):
    # unbound str.strip 強制 plain str：__str__ 回傳 str subclass 實例（或其
    # strip／__format__ 被覆寫）時也不殘留 subclass 身分，與快照 materialize 一致。
    return str.strip(str(getattr(cfg, attr, '') or ''))


def _safe_cfg_text(cfg, attr):
    """單一欄位的安全字串化：任何轉型失敗（含屬性存取／__str__ 觸發的 SystemExit）
    都視同空字串（只停用該管道）；KeyboardInterrupt／GeneratorExit 仍向外傳播。"""
    try:
        return _cfg_text(cfg, attr)
    except (KeyboardInterrupt, GeneratorExit):
        raise
    except BaseException:
        return ''


def _recipient_pairs(to_text):
    """解析收件人字串為 (display_name, addr) 對：略過空地址、依地址去重保序。

    以 ``email.utils.getaddresses`` 解析（支援逗號分隔與 display name），
    同一地址只保留首次出現及其 display name，後續重複項直接略過。
    本函式不設任何 try：解析例外由呼叫端決定如何歸類（``_send_email``
    在設定階段吞為零地址、``channel_configured`` 由外層邊界吞為未設定），
    KeyboardInterrupt／GeneratorExit 一律不經此函式處理、任由呼叫端傳播。
    """
    pairs = []
    seen = set()
    for name, addr in getaddresses([to_text]):
        if not addr or addr in seen:
            continue
        seen.add(addr)
        pairs.append((name, addr))
    return pairs


def _format_recipient(name, addr):
    """組裝單一收件人的 To 標頭片段：優先用 ``formataddr``，非 ASCII 地址回退原始形式。

    ``formataddr`` 會無條件把 addr 以 ASCII 編碼（如 'User <é@x>' 觸發
    UnicodeEncodeError），在建立 SMTP 之前就拋錯、被誤報為送出失敗；
    未具名位址則由 HEAD 起就直接以原始字串寫入標頭、延至 smtplib 的
    SMTPUTF8 閘門才判定，本函式維持與 HEAD 相同的延遲判定。回退時以
    f'{name} <{addr}>' 原樣組裝：name／addr 均來自已通過 CR/LF／C0/C1/DEL 檢查
    （header injection 防護）的 TO_EMAIL，不引入新標頭注入面。
    KeyboardInterrupt／GeneratorExit 非 Exception 子類別，不會在此被攔截。
    """
    if not name:
        return addr
    try:
        return formataddr((name, addr))
    except Exception:
        return f'{name} <{addr}>'


def channel_configured(cfg, channel):
    """依「存在性 + 佔位符」語意判斷通知管道是否已設定（僅鏡像此語意，不驗證格式）。

    與各管道發送前的啟用判斷一致：欄位 str()+strip 後非空、且非 YOUR_
    （Email 收件人為 RECEIVER_）佔位符。支援 'line'／'email'／'telegram'，
    未知 channel 回 False；單一欄位轉型失敗（含屬性存取／__str__ 觸發的
    SystemExit）僅使該管道視為未設定，不會因此拋出；KeyboardInterrupt／
    GeneratorExit 仍向外傳播。此判斷只鏡像存在性＋佔位符語意、不做格式驗證，
    故與實際發送結果有偏差時只會高估逾時預算，不會低估。

    Email 收件人採逐地址佔位符語意（與 ``_send_email`` 對齊）：經
    ``_recipient_pairs`` 以安全讀取的 TO_EMAIL 字串解析後，只要至少一位
    地址非空且非 RECEIVER_ 開頭即視為已設定；全部佔位符（單一或多位）
    或無任何地址（如 ','）皆視為未設定。解析本身只對已安全字串化的
    plain str 操作，例外仍由本函式外層邊界 fail-safe 歸為 False。
    """
    try:
        if channel == 'line':
            token = _safe_cfg_text(cfg, 'LINE_CHANNEL_ACCESS_TOKEN')
            user_id = _safe_cfg_text(cfg, 'LINE_USER_ID')
            return bool(token and user_id
                        and not token.startswith('YOUR_')
                        and not user_id.startswith('YOUR_'))
        if channel == 'email':
            user = _safe_cfg_text(cfg, 'GMAIL_USER')
            password = _safe_cfg_text(cfg, 'GMAIL_PASSWORD')
            to_email = _safe_cfg_text(cfg, 'TO_EMAIL')
            # 逐地址判斷：_recipient_pairs 已略過空地址並去重，只要任一
            # 保留地址非 RECEIVER_ 佔位符即視為已設定（混合佔位符＋真實
            # 地址時為 True，全佔位符或零地址如 ',' 為 False）；解析 plain
            # str 若拋例外由外層邊界 fail-safe 歸 False。
            recipients = _recipient_pairs(to_email) if to_email else []
            return bool(user and password
                        and not user.startswith('YOUR_')
                        and not password.startswith('YOUR_')
                        and any(addr and not addr.startswith('RECEIVER_')
                                for _name, addr in recipients))
        if channel == 'telegram':
            token = _safe_cfg_text(cfg, 'TELEGRAM_BOT_TOKEN')
            chat_id = _safe_cfg_text(cfg, 'TELEGRAM_CHAT_ID')
            return bool(token and chat_id
                        and not token.startswith('YOUR_')
                        and not chat_id.startswith('YOUR_'))
    except (KeyboardInterrupt, GeneratorExit):
        raise
    except BaseException:
        return False
    return False


def _header_has_newline(value):
    """header 值是否含 CR/LF 或其他 C0/C1/DEL 控制字元（防 header injection）。

    拒絕範圍為 ``[\\x00-\\x1f\\x7f-\\x9f]``（含 CR/LF、DEL 與 C1，與 LINE
    token 檢查範圍一致）：其餘控制字元若只靠 CR/LF 檢查，會一路溜到
    MIME 層。函式名維持既有（內部使用，呼叫端不變）。轉型失敗視為無
    換行：後續 MIME 指派／送出時仍會拋出，由管道邊界統一記類別名。
    正常 Email／主旨不含這些字元，不受影響。
    """
    try:
        text = str(value)
    except Exception:
        return False
    return re.search(r'[\x00-\x1f\x7f-\x9f]', text) is not None


def _snapshot_secrets_impl(cfg, own_attrs=(), keys=None):
    """在 HTTP 請求前快照 cfg 的機密欄位（預設 ``SECRET_KEYS``，順序與 sanitize_util 一致），
    同時回傳 (stripped 快照, unstripped 原值 dict)；``_snapshot_secrets`` 為只回
    前者的相容入口，Email 管道經本函式以 ``keys`` 限定只快照 own 欄位取得兩者
    （Email 無 HTTP 內文遮罩需要，快照全部欄位會無謂消耗後續管道的狀態化值）。

    unstripped 原值由同一次 materialize 派生（``str.strip(mat, '')`` 以 unbound
    base-class strip 強制 plain ``str`` 且不剝任何字元），供 Email header 檢查
    使用：只看 stripped 值會讓 strip() 吃掉頭尾的 CR/LF／C0/C1/DEL 控制字元而漏檢，
    檢查 unstripped 原值與實際送出的 stripped 值兩個視角，可同時保證「驗證的
    值」與「送出的值」同源（不對 cfg 二次讀取）且 plain 字串行為與舊版逐字
    一致。LINE／Telegram 不用 unstripped dict。

    config 可能在請求進行中被就地原子輪替（同一 module 物件換值），錯誤訊息
    組裝時只讀「當下 cfg」會漏掉實際送出的舊憑證；故先快照，失敗時再與最新
    cfg 聯集脫敏。

    每欄位只 materialize 一次：一次 ``getattr(cfg, key, '')`` 後以
    ``str.strip(str(raw or ''))`` 轉成 plain ``str`` 存入快照（與 ``_cfg_text``
    的送出值正規化一致：None／False／0／''／[] 等 falsy 短路為 ''、不呼叫
    其 ``__str__``；True→'True'、整數→十進位字串、' tok '→'tok'；不做 NFC，
    脫敏端 sanitize_util 會對兩邊同樣正規化）。plain ``str`` 由 unbound
    base-class ``str.strip`` 強制：即使 ``__str__`` 回傳 ``str`` subclass
    實例（例如回傳 self）、或該 subclass 覆寫了 ``strip``／``__format__``，
    結果仍是精確的 plain ``str``（且對 raw 只呼叫一次 ``__str__``；普通
    ``str``／``int`` 等值的結果與舊寫法相同）。plain ``str`` 不可變：輪替或
    原物件之後的狀態變化都改不到已快照的值，且呼叫端之後直接讀快照屬性
    即可，不得再經 ``_cfg_text`` 對快照重複 materialize（有狀態 ``__str__``
    只應被呼叫一次，否則送出值與快照值可能分岔而遮不到實際送出的憑證）。

    跨管道消耗：每個管道的快照都對全部 ``SECRET_KEYS`` 各 materialize
    一次，故狀態化 auxiliary 值可能已被較早管道消耗（如 Telegram token
    先被 LINE 快照以 auxiliary 身分轉型一次）；但送出管道一律送出自己
    那次快照 materialize 的值，並以該值遮罩（sent == own-snapshot 值）。

    例外矩陣（涵蓋 ``getattr`` 與 ``or``／bool／len／``str``／unbound
    ``str.strip`` 兩階段）：KeyboardInterrupt／GeneratorExit 一律原樣
    向外傳播；其他 BaseException 若 ``key`` 屬本管道 ``own_attrs``，
    原樣向上拋（不包裝，由管道外層邊界歸類為 FAILED「設定值轉型失敗」、
    保留原始例外類別名）；若為 auxiliary 的 masking-only 欄位，則以 ''
    佔位並繼續迴圈——own 欄位可能排在其後，中斷迴圈會誤殺本管道真正
    需要的憑證。屬性缺失經 ``getattr`` 預設值回 ''，不視為失敗；注意
    ``getattr`` 預設值無法區分「屬性缺失」與 property／``__getattr__``
    拋出的 ``AttributeError``，後者同樣回 ''（own 欄位此時走未設定
    DISABLED 而非轉型失敗），與 ``_cfg_text`` 語意一致。"""
    values = {}
    raw_values = {}
    for key in (SECRET_KEYS if keys is None else keys):
        try:
            raw = getattr(cfg, key, '')
            materialized = str(raw or '')
            # unstripped 原值與 stripped 送出值由同一次 __str__ materialize 派生：
            # str.strip(mat, '') 以 unbound base-class strip 強制 plain str 且不剝
            # 任何字元（空 chars），故頭尾 CR/LF／C0/C1/DEL 不會被吃掉而漏過 header 檢查。
            raw_values[key] = str.strip(materialized, '')
            values[key] = str.strip(materialized)
        except (KeyboardInterrupt, GeneratorExit):
            raise
        except BaseException:
            if key in own_attrs:
                raise
            values[key] = ''
            raw_values[key] = ''
    return types.SimpleNamespace(**values), raw_values


def _snapshot_secrets(cfg, own_attrs=()):
    """快照 cfg 的機密欄位並只回 stripped 快照（見 ``_snapshot_secrets_impl``）。"""
    snapshot, _raw_values = _snapshot_secrets_impl(cfg, own_attrs)
    return snapshot


def _mask_http_body(text, limit, config, *extra_configs):
    """以多份 cfg（送出前快照 + 當下最新 cfg）聯集脫敏 HTTP 回應內文。

    只做一次 sanitize_util pass：所有 config 的精確／編碼變體合併後最長優先
    套用，之後才跑一般樣式規則，避免兩次 pass 之間樣式規則先把長機密吃掉
    一半，使第二份 cfg 的值無法完整比對而漏出。最後以 one_line 壓成單行
    並套用長度上限（本模組不另訂遮蔽規則）。"""
    masked = sanitize_truncated(
        text, limit, config=config, extra_configs=extra_configs)
    return one_line(masked, limit)


def _http_post(url, timeout=10, allow_redirects=False, **kwargs):
    """延遲匯入 requests 後送出 HTTP POST（安全預設：逾時 10 秒、不跟隨轉址）。

    HTTP 套件缺失或損壞只讓 LINE／Telegram 管道失敗（由各管道既有的
    try/except 記錄類別名），不影響純 SMTP 的 Email 路徑，也不讓排程器
    在啟動階段因匯入失敗而無法建立 logging。
    """
    import requests
    return requests.post(url, timeout=timeout, allow_redirects=allow_redirects, **kwargs)


# PR #19 整合不變量（#19 已合併）：權限檢查必須活在 provider 內、且每次
# 呼叫都檢查；被權限阻擋的 config 必須能與不可讀的 config 由呼叫端區分；
# 只在外層 wrapper 做一次性檢查並不足夠（provider 每次回傳的都可能是新
# 狀態）。另可以 send_gate 在不可逆送出點前重驗（見 send_notification）。
def _call_provider(cfg_provider, result):
    """呼叫 cfg_provider；任何失敗皆視為 config 不可用並回傳 None。

    SystemExit 一併視為不可用：config.py 頂層 sys.exit() 不得終止排程器。
    KeyboardInterrupt／GeneratorExit 屬 BaseException，維持向外傳播。
    只記錄例外類別名至 result.provider_error_types，不記錄訊息原文。
    """
    try:
        return cfg_provider()
    except SystemExit as e:
        result.provider_error_types.append(one_line(e.__class__.__name__, 100))
        return None
    except Exception as e:
        result.provider_error_types.append(one_line(e.__class__.__name__, 100))
        return None


def _send_line(cfg, text, result, send_gate=None, http_error_detail=HTTP_ERROR_DETAIL_STATUS, *, rich=None):
    _phase = 'config'
    try:
        # 先快照、再由快照派生送出憑證：遮罩集合必然包含實際送出的值
        # （config 可能在請求進行中被就地輪替）。快照值已是只 materialize
        # 一次的 plain str，直接讀取，不得再經 _cfg_text 重複轉型；own
        # 欄位轉型失敗由 _snapshot_secrets 原樣拋出，在此 _phase='config'
        # 階段歸入「設定值轉型失敗」，auxiliary 欄位失敗不連累 LINE 送出。
        secret_snapshot = _snapshot_secrets(
            cfg, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
        line_token = secret_snapshot.LINE_CHANNEL_ACCESS_TOKEN
        line_user_id = secret_snapshot.LINE_USER_ID
        if bool(line_token) != bool(line_user_id):
            _emit(result, 'warning', 'LINE 通知未啟用：LINE_CHANNEL_ACCESS_TOKEN 與 LINE_USER_ID 只設定了其中一個，已略過。',
                  event={'channel': 'line', 'outcome': 'warning', 'reason': 'incomplete_configuration'})
        elif line_user_id and not re.fullmatch(r'[UCR][0-9a-f]{32}', line_user_id):
            _emit(result, 'warning', 'LINE 通知警告：LINE_USER_ID 格式看起來不對（應為 U + 32 碼小寫十六進位；群組 C*/房間 R* 亦接受），仍會嘗試送出；若失敗請檢查此值。',
                  event={'channel': 'line', 'outcome': 'warning', 'reason': 'invalid_recipient_format'})
        if not line_token or not line_user_id or line_token.startswith('YOUR_') or line_user_id.startswith('YOUR_'):
            _emit(result, 'info', 'LINE 通知未設定（LINE_CHANNEL_ACCESS_TOKEN / LINE_USER_ID 缺一或未修改），略過。',
                  event={'channel': 'line', 'outcome': 'disabled', 'reason': 'not_configured'})
            return DISABLED
        elif not line_token.isascii() or re.search(r'[\s\x00-\x1f\x7f-\x9f]', line_token):
            _emit(result, 'warning', 'LINE 通知警告：LINE_CHANNEL_ACCESS_TOKEN 含有空白或控制字元，已略過。',
                  event={'channel': 'line', 'outcome': 'disabled', 'reason': 'invalid_token'})
            return DISABLED
        _phase = 'send'
        message = rich.line_flex if rich else None
        if message is None:
            line_text = text
            if len(line_text) > 4500:  # LINE 上限 5000 字，保留餘裕
                line_text = line_text[:4500] + '\n…(訊息過長已截斷)'
            message = {'type': 'text', 'text': line_text}
        if send_gate is not None and not send_gate():
            return _BLOCKED
        resp = _http_post(
            'https://api.line.me/v2/bot/message/push',
            headers={'Authorization': f'Bearer {line_token}', 'Content-Type': 'application/json'},
            json={'to': line_user_id, 'messages': [message]},
        )
        # 實際收到 HTTP 回應即立刻記錄狀態碼（任何 _emit 之前），供呼叫端診斷；
        # 此時尚未讀取回應內文，status 模式亦同。狀態碼必須是 plain int
        # （bool 子類別／字串／惡意 __format__ 物件一律拒絕）：型別不符時以
        # 固定訊息拋 TypeError 由本管道邊界記類別名，絕不格式化原始值，
        # 也不記錄 http_statuses（type(True) is bool，非 int）。
        _raw_status = resp.status_code
        if type(_raw_status) is not int:
            raise TypeError('HTTP 狀態碼不是 int 型別')
        _status = _raw_status
        result.http_statuses['line'] = _status
        if _status == 200:
            _emit(result, 'info', 'LINE notification sent successfully.',
                  event={'channel': 'line', 'outcome': 'sent'})
            return SENT
        if type(http_error_detail) is str and http_error_detail == HTTP_ERROR_DETAIL_MASKED_BODY:
            _emit(result, 'error', f"Failed to send LINE notification: HTTP {_status} {_mask_http_body(resp.text, 120, secret_snapshot, cfg)}",
                  event={'channel': 'line', 'outcome': 'failed', 'reason': 'http_error', 'http_status': _status})
        else:
            # 預設 status 模式：只留狀態碼，絕不存取 resp.text／脫敏器，
            # 未知伺服器原文不會經訊息進到呼叫端 sink／持久 log。
            _emit(result, 'error', f'Failed to send LINE notification: HTTP {_status} (response body omitted)',
                  event={'channel': 'line', 'outcome': 'failed', 'reason': 'http_error', 'http_status': _status})
        return FAILED
    except (KeyboardInterrupt, GeneratorExit):
        raise
    except BaseException as e:
        _err_name = one_line(e.__class__.__name__, 100)
        result.error_types['line'] = _err_name
        if _phase == 'config':
            _emit(result, 'error', f'LINE 通知設定值轉型失敗（{_err_name}），已略過 LINE 管道。',
                  event={'channel': 'line', 'outcome': 'failed', 'reason': 'configuration_error'})
        else:
            _emit(result, 'error', f'Failed to send LINE notification: {_err_name}',
                  event={'channel': 'line', 'outcome': 'failed', 'reason': 'transport_error'})
        return FAILED


def _send_email(cfg, text, subject, result, send_gate=None, *, rich=None):
    """Email 管道：以明確 SMTP 生命週期送出訊息。

    TO_EMAIL 支援多收件人（逗號分隔，可含 display name），以
    ``_recipient_pairs``（``email.utils.getaddresses``）解析、去重保序。
    信封（envelope）只由驗證、去重、過濾佔位符後的 ``to_addrs`` 決定：
    明顯傳入 ``send_message(msg, to_addrs=list(recipients))``，不由原始
    To 標頭推導，避免同一地址重複 RCPT、或佔位符地址被排在後面仍被
    嘗試送出；To 標頭由同一批保留的 (name, addr) 以 ``_format_recipient``
    重新組裝，保留 display name。SMTP 接受訊息僅代表伺服器已收下，
    不保證最終送達收件匣（可能被歸入垃圾郵件或在上層被丟棄）。

    RECEIVER_ 佔位符採逐地址語意（先去重、再逐位過濾）：

    - 全部收件人皆為 RECEIVER_ → DISABLED，沿用既有「未設定」info
      訊息、不建立 SMTP（涵蓋舊單一 'RECEIVER_EMAIL@gmail.com'）；
    - 無任何地址且無佔位符（如 ','）→ FAILED，沿用既有零地址錯誤
      訊息、不建立 SMTP；
    - 部分為 RECEIVER_ → warning（只含佔位符與收件者數量、絕不含
      地址）後略過佔位符，僅送往其餘收件人；
    - 無佔位符 → 正常送出。另 GMAIL_USER／GMAIL_PASSWORD 缺一或
      YOUR_ 前綴、或 TO_EMAIL 為空，仍在解析前以既有守衛回 DISABLED。

    send_message 回傳拒收 dict：只要至少一位收件人未被拒收即視為 sent，但
    不宣稱所有收件人都收到；部分拒收另發含數量的 warning，全部拒收則 failed。
    拒收計數以去重、過濾後的 ``recipients`` 為準，與信封同源。

    憑證快照紀律：與 LINE／Telegram 相同，先以 ``_snapshot_secrets_impl``
    對 Email own 欄位（GMAIL_USER／GMAIL_PASSWORD／TO_EMAIL）快照一次，
    之後所有用途（登入密碼、From／To 派生值、header 檢查）一律由該次快照
    派生，不再對 cfg 二次讀取（有狀態 cfg 第二次讀取拋例外或換值不得使
    「驗證的值」與「送出的值」分岔）；own 欄位快照失敗原樣拋入本管道
    ``_phase='config'`` 邊界歸 FAILED「設定值轉型失敗」。本快照只取 Email
    own 欄位（不快照全部 ``SECRET_KEYS``），故不消耗 LINE／Telegram 欄位的
    狀態化值，跨管道消耗計數與既有 LINE→Telegram 語意一致。header 檢查同時看快照的
    unstripped 原值（避免 stripped 的 strip() 吃掉頭尾 CR/LF／C0/C1/DEL 而漏檢，
    與舊版 raw getattr 檢查語意一致）與實際寫入的 stripped 派生值。
    """
    _phase = 'config'
    try:
        # 先快照、再由快照派生所有用途（比照 LINE／Telegram）：快照值已是只
        # materialize 一次的 plain str，直接讀取，不得再經 _cfg_text 或 raw
        # getattr 對 cfg 二次讀取；own 欄位轉型失敗由 _snapshot_secrets_impl
        # 原樣拋出，在此 _phase='config' 階段歸入「設定值轉型失敗」。
        secret_snapshot, raw_values = _snapshot_secrets_impl(
            cfg, ('GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'),
            keys=('GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
        # password 的 unstripped 原值無 header 檢查用途（只查 user/to，皆不在
        # header 以外洩漏面），快照後立即丟棄該副本，不讓密碼明文多留一份。
        raw_values.pop('GMAIL_PASSWORD', None)
        gmail_password = secret_snapshot.GMAIL_PASSWORD
        gmail_user = secret_snapshot.GMAIL_USER
        to_email = secret_snapshot.TO_EMAIL
        if not gmail_user or not gmail_password or gmail_user.startswith('YOUR_') or gmail_password.startswith('YOUR_') or not to_email:
            _emit(result, 'info', 'Email 通知未設定（GMAIL_USER / GMAIL_PASSWORD / TO_EMAIL 缺一或未修改），略過。',
                  event={'channel': 'email', 'outcome': 'disabled', 'reason': 'not_configured'})
            return DISABLED
        # header injection 防護：CR/LF 可在標頭注入額外欄位；在建構訊息與 SMTP 之前拒絕。
        # 同時檢查快照的 unstripped 原值（避免 strip() 吃掉頭尾換行）與實際寫入
        # From/To 的派生值，兩者都來自同一次快照 materialize、不對 cfg 二次讀取。
        # Subject 以 unbound str.strip(..., '') 強制 plain str 且只 materialize
        # 一次（str subclass 可能帶狀態／副作用），驗證與指派都用同一個
        # subject_text，不再重複 str(subject)。
        subject_text = str.strip(str(subject), '')
        if (_header_has_newline(raw_values.get('GMAIL_USER', ''))
                or _header_has_newline(raw_values.get('TO_EMAIL', ''))
                or _header_has_newline(gmail_user)
                or _header_has_newline(to_email)
                or _header_has_newline(subject_text)):
            _emit(result, 'error', 'Email 通知未送出：GMAIL_USER／TO_EMAIL／主旨含換行字元或 C0/C1/DEL 控制字元（header injection 防護），已略過 Email 管道。',
                  event={'channel': 'email', 'outcome': 'failed', 'reason': 'invalid_header'})
            return FAILED
        # 多收件人語意（仍屬 _phase='config'、建 SMTP 之前）：以
        # _recipient_pairs 解析逗號分隔清單（去重保序、保留首次 display
        # name），再逐地址略過 RECEIVER_ 佔位符，使信封、To 標頭與拒收
        # 計數都以同一批保留收件人為準。解析失敗吞為零地址（與既有
        # 語意一致），下方依「有無佔位符」分流 DISABLED／FAILED。
        try:
            pairs = _recipient_pairs(to_email)
        except (KeyboardInterrupt, GeneratorExit):
            raise
        except Exception:
            pairs = []
        kept = [(name, addr) for name, addr in pairs
                if not addr.startswith('RECEIVER_')]
        dropped = len(pairs) - len(kept)
        recipients = [addr for _name, addr in kept]
        if not recipients:
            if dropped:
                _emit(result, 'info', 'Email 通知未設定（GMAIL_USER / GMAIL_PASSWORD / TO_EMAIL 缺一或未修改），略過。',
                      event={'channel': 'email', 'outcome': 'disabled', 'reason': 'not_configured'})
                return DISABLED
            _emit(result, 'error', 'Email 通知未送出：TO_EMAIL 未包含任何收件地址，已略過 Email 管道。',
                  event={'channel': 'email', 'outcome': 'failed', 'reason': 'invalid_recipient_list'})
            return FAILED
        if dropped:
            # 只回報數量、絕不含任何地址（含佔位符與真實地址）。
            _emit(result, 'warning', f'Email 通知警告：TO_EMAIL 含 {dropped} 位 RECEIVER_ 佔位符收件地址，已略過，僅送往其餘 {len(recipients)} 位收件者。',
                  event={'channel': 'email', 'outcome': 'warning', 'reason': 'placeholder_recipients_skipped'})
        _phase = 'send'
        html = rich.email_html if rich else None
        msg = MIMEMultipart('alternative') if html is not None else MIMEMultipart()
        msg['From'] = gmail_user
        msg['To'] = ', '.join(_format_recipient(name, addr) for name, addr in kept)
        msg['Subject'] = subject_text
        msg.attach(MIMEText(text, 'plain', 'utf-8'))
        if html is not None:
            msg.attach(MIMEText(html, 'html', 'utf-8'))

        context = ssl.create_default_context()
        server = smtplib.SMTP('smtp.gmail.com', 587, timeout=30)
        accepted = False
        try:
            server.starttls(context=context)
            if send_gate is not None and not send_gate():
                return _BLOCKED
            server.login(gmail_user, gmail_password)
            if send_gate is not None and not send_gate():
                return _BLOCKED
            refused = server.send_message(msg, to_addrs=list(recipients))
            # send_message 成功時回傳拒收 dict；None／其他型別（自訂 SMTP）
            # 不代表已接受，不得計為 sent。
            if not isinstance(refused, dict):
                _emit(result, 'warning', 'Email 通知未送達：SMTP send_message 未回傳拒收清單，Email 管道視為失敗。',
                      event={'channel': 'email', 'outcome': 'failed', 'reason': 'smtp_response_invalid'})
                return FAILED
            # 以實際鍵集合計數、不信任 hostile dict 的 len()：只算「確實是本次
            # 解析出的收件人」的拒收鍵（空字串鍵不代表任何收件人，自然不計）。
            # dict.keys() 走基底類別實作，避免子類別覆寫 __iter__ 時漏掉真實鍵。
            refused_addrs = set(dict.keys(refused))
            refused_count = sum(1 for addr in recipients if addr in refused_addrs)
            if refused_addrs - {''} and refused_count == 0:
                # 伺服器回報非空拒收鍵、卻與收件人完全對不上：無法確認是哪一位
                # 被拒，保守視為失敗，不得宣稱 sent。
                _emit(result, 'warning', 'Email 通知未送達：SMTP 拒收回報與收件人無法對應，保守視為失敗。',
                      event={'channel': 'email', 'outcome': 'failed', 'reason': 'smtp_refusal_unmatched'})
                return FAILED
            accepted_count = len(recipients) - refused_count
            accepted = accepted_count > 0
            if not accepted:
                _emit(result, 'warning', f'Email 通知未送達：SMTP 伺服器拒收全部 {len(recipients)} 位收件者，Email 管道視為失敗。',
                      event={'channel': 'email', 'outcome': 'failed', 'reason': 'smtp_all_refused'})
                return FAILED
            if refused_count:
                # 部分送達：不宣稱所有收件人都收到，只回報接受／拒收數量。
                _emit(result, 'warning', f'Email 通知部分送達：{len(recipients)} 位收件者中 {refused_count} 位被 SMTP 伺服器拒收、{accepted_count} 位已接受；請檢查被拒收的地址。',
                      event={'channel': 'email', 'outcome': 'partial',
                             'accepted': accepted_count, 'refused': refused_count})
            else:
                _emit(result, 'info', 'Email notification sent successfully.',
                      event={'channel': 'email', 'outcome': 'sent'})
            return SENT
        finally:
            # 明確清理：成敗都要關閉連線；清理失敗不得掩蓋原始例外。
            try:
                server.quit()
            except (KeyboardInterrupt, GeneratorExit):
                # 中斷發生於清理階段：先關閉 socket（吞掉關閉自身的任何例外），
                # 再把原始中斷往外傳，避免連線洩漏。
                try:
                    server.close()
                except BaseException:
                    pass
                raise
            except BaseException as e:
                _err_name = one_line(e.__class__.__name__, 100)
                if accepted:
                    _emit(result, 'warning', f'Email 已送出，但 SMTP 連線關閉失敗（{_err_name}）；不影響已送達結果。',
                          event={'channel': 'email', 'outcome': 'warning', 'reason': 'smtp_close_error'})
                else:
                    _emit(result, 'warning', f'SMTP 連線關閉失敗（{_err_name}）。',
                          event={'channel': 'email', 'outcome': 'warning', 'reason': 'smtp_close_error'})
                try:
                    server.close()
                except (KeyboardInterrupt, GeneratorExit):
                    raise
                except BaseException:
                    pass
    except (KeyboardInterrupt, GeneratorExit):
        raise
    except BaseException as e:
        _err_name = one_line(e.__class__.__name__, 100)
        result.error_types['email'] = _err_name
        if _phase == 'config':
            _emit(result, 'error', f'Email 通知設定值轉型失敗（{_err_name}），已略過 Email 管道。',
                  event={'channel': 'email', 'outcome': 'failed', 'reason': 'configuration_error'})
        else:
            _emit(result, 'error', f'Failed to send Email notification: {_err_name}',
                  event={'channel': 'email', 'outcome': 'failed', 'reason': 'transport_error'})
        return FAILED


def _send_telegram(cfg, text, result, send_gate=None, http_error_detail=HTTP_ERROR_DETAIL_STATUS, *, rich=None):
    _phase = 'config'
    try:
        # 先快照、再由快照派生送出憑證：遮罩集合必然包含實際送出的值
        # （config 可能在請求進行中被就地輪替）。快照值已是只 materialize
        # 一次的 plain str，直接讀取，不得再經 _cfg_text 重複轉型；own
        # 欄位轉型失敗由 _snapshot_secrets 原樣拋出，在此 _phase='config'
        # 階段歸入「設定值轉型失敗」，auxiliary 欄位失敗不連累 Telegram 送出。
        secret_snapshot = _snapshot_secrets(
            cfg, ('TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
        telegram_token = secret_snapshot.TELEGRAM_BOT_TOKEN
        telegram_chat_id = secret_snapshot.TELEGRAM_CHAT_ID
        if telegram_token and telegram_chat_id and not telegram_token.startswith('YOUR_') and not telegram_chat_id.startswith('YOUR_'):
            if not re.fullmatch(r'[0-9]{5,}:[A-Za-z0-9_-]{10,}', telegram_token):
                _emit(result, 'warning', 'Telegram 通知警告：TELEGRAM_BOT_TOKEN 格式看起來不對，已略過。',
                      event={'channel': 'telegram', 'outcome': 'disabled', 'reason': 'invalid_token'})
                return DISABLED
            _phase = 'send'
            payload = {'chat_id': telegram_chat_id, 'disable_web_page_preview': True}
            if rich and rich.telegram_text is not None and rich.telegram_entities is not None:
                # Truncating after rendering would invalidate UTF-16 entity offsets.
                payload.update(text=rich.telegram_text, entities=rich.telegram_entities)
            else:
                payload['text'] = text if len(text) <= 4000 else text[:4000] + '\n…(訊息過長已截斷)'
            if send_gate is not None and not send_gate():
                return _BLOCKED
            resp = _http_post(
                f'https://api.telegram.org/bot{telegram_token}/sendMessage',
                json=payload,
            )
            # 實際收到 HTTP 回應即立刻記錄狀態碼（任何 _emit／json() 之前）。
            # 狀態碼必須是 plain int，否則固定訊息 TypeError 交由本管道
            # 邊界記類別名（絕不格式化原始值、不記錄 http_statuses）。
            _raw_status = resp.status_code
            if type(_raw_status) is not int:
                raise TypeError('HTTP 狀態碼不是 int 型別')
            _status = _raw_status
            result.http_statuses['telegram'] = _status
            # 200 時兩種模式都必須解析 body 判斷 ok（ok 非布林真值／非 dict／
            # 無法解析仍算失敗，ValueError 比照 {}）；非 200 且非 masked
            # 模式則完全不碰 json()／text／description／脫敏器。
            # json() 拋出的其他例外（如 RuntimeError）維持既有行為，
            # 向外傳到本管道邊界統一記類別名。
            body = None
            if _status == 200 or (type(http_error_detail) is str and http_error_detail == HTTP_ERROR_DETAIL_MASKED_BODY):
                try:
                    body = resp.json()
                except ValueError:
                    body = {}
            if _status == 200 and isinstance(body, dict) and body.get('ok') is True:
                _emit(result, 'info', 'Telegram notification sent successfully.',
                      event={'channel': 'telegram', 'outcome': 'sent'})
                return SENT
            if type(http_error_detail) is str and http_error_detail == HTTP_ERROR_DETAIL_MASKED_BODY:
                desc = _mask_http_body(
                    body.get('description', resp.text) if isinstance(body, dict) else resp.text,
                    500, secret_snapshot, cfg)
                _emit(result, 'error', f'Failed to send Telegram notification: HTTP {_status} {desc}',
                      event={'channel': 'telegram', 'outcome': 'failed', 'reason': 'http_error', 'http_status': _status})
            else:
                # 預設 status 模式：只留狀態碼，未知伺服器原文不進訊息／log。
                _emit(result, 'error', f'Failed to send Telegram notification: HTTP {_status} (response body omitted)',
                      event={'channel': 'telegram', 'outcome': 'failed', 'reason': 'http_error', 'http_status': _status})
            return FAILED
        elif telegram_token or telegram_chat_id:
            _placeholder_parts = []
            if telegram_token.startswith('YOUR_'):
                _placeholder_parts.append('TELEGRAM_BOT_TOKEN 仍是 YOUR_ 開頭的佔位符（placeholder）')
            if telegram_chat_id.startswith('YOUR_'):
                _placeholder_parts.append('TELEGRAM_CHAT_ID 仍是 YOUR_ 開頭的佔位符（placeholder）')
            if _placeholder_parts:
                _emit(result, 'warning', 'Telegram 通知未啟用：' + '；'.join(_placeholder_parts) + '，請填入實際值，已略過。',
                      event={'channel': 'telegram', 'outcome': 'disabled', 'reason': 'placeholder_configuration'})
            else:
                _emit(result, 'warning', 'Telegram 通知未啟用：TELEGRAM_BOT_TOKEN 與 TELEGRAM_CHAT_ID 必須同時設定，已略過。',
                      event={'channel': 'telegram', 'outcome': 'disabled', 'reason': 'incomplete_configuration'})
            return DISABLED
        _emit(result, 'info', 'Telegram 通知未設定（TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 皆為空），略過。',
              event={'channel': 'telegram', 'outcome': 'disabled', 'reason': 'not_configured'})
        return DISABLED
    except (KeyboardInterrupt, GeneratorExit):
        raise
    except BaseException as e:
        _err_name = one_line(e.__class__.__name__, 100)
        result.error_types['telegram'] = _err_name
        if _phase == 'config':
            _emit(result, 'error', f'Telegram 通知設定值轉型失敗（{_err_name}），已略過 Telegram 管道。',
                  event={'channel': 'telegram', 'outcome': 'failed', 'reason': 'configuration_error'})
        else:
            _emit(result, 'error', f'Failed to send Telegram notification: {_err_name}',
                  event={'channel': 'telegram', 'outcome': 'failed', 'reason': 'transport_error'})
        return FAILED


def _stopped_early_message(result):
    """stopped_early 的固定訊息；provider 例外只附類別名（不含訊息原文）。"""
    suffix = ''
    if result.provider_error_types:
        # 類別名來自例外物件，可能被惡意改寫成含換行的字串：壓成單行並限長（log 注入防護）。
        names = ', '.join(one_line(name, 100) for name in result.provider_error_types)
        suffix = f"（provider 例外類別：{names}）"
    return '通知設定已失效（config 刪除/不可讀/內容無效），略過剩餘通知管道' + suffix


def send_notification(cfg_provider, text, subject=DEFAULT_SUBJECT, message_sink=None, send_gate=None, http_error_detail=HTTP_ERROR_DETAIL_STATUS, event_sink=None, *, rich: RichMessage | None = None):
    """依序嘗試 LINE → Email → Telegram 三管道，回傳 NotificationResult。

    rich 可提供已驗證的票價通知格式。未提供的管道沿用 text，Email
    保留純文字版本。每個管道只送一次，失敗時不另送純文字。

    cfg_provider 為可呼叫物件：首查（LINE 前）與每之後的管道前各呼叫一次，
    回傳設定物件或 None；None（含 provider 拋例外）即停止後續管道，
    已送達管道的結果保留於回傳值中。各管道彼此獨立，任何管道失敗
    （含設定值轉型例外）都不會拋出至呼叫端或阻斷其他管道。

    message_sink 可選：每則 (level, text) 訊息在加入 result.messages 後
    立即以 sink(level, text) 呼叫（供呼叫端即時呈現）；sink 拋出的例外
    會被吞掉，不影響發送流程。

    event_sink 可選：只有明確標註的事件會以 sink(level, event_dict) 送出；
    event dict 只含固定 channel/outcome/reason code 及 plain numeric status／
    bounded recipient counts，不含 message、exception name、response body 或
    recipient address。此 sink 與 message_sink 分離，不改變原有 callback signature。

    send_gate 可選：在每個不可逆送出點（LINE POST、SMTP login、
    SMTP send_message、Telegram POST）前呼叫；回傳 False 即停止後續
    管道並將 stopped_early 設為 True（該管道維持 disabled，不算失敗）。
    供呼叫端注入權限／版本重驗（#19），與 cfg_provider 的每管道重驗互補。
    send_gate 拋出例外時比照該管道失敗處理（記入 error_types、其餘管道
    照常嘗試、stopped_early 維持 False）；KeyboardInterrupt／GeneratorExit
    仍向外傳播。

    http_error_detail 可選（預設 ``'status'``）：只有 plain str（型別
    精確為 ``str``）且值精確等於 ``'masked_body'`` 才啟用 masked 模式
    ——LINE／Telegram 的 HTTP 錯誤內文經單一脫敏後寫入錯誤訊息（供互動
    式環境即時診斷）；其餘任何值（None／打錯字／str 子類別／其他型別，
    含 ``__eq__`` 永遠回 True 或拋例外的敵意物件——型別先行檢查，絕不
    觸發其 ``__eq__``）一律 degrade 為 ``'status'``，不拋例外。本模組
    匯出的常數皆為 plain str，正常呼叫端以常數傳入不受影響。
    status 模式下錯誤訊息只含 HTTP 狀態碼與「(response body omitted)」，
    且絕不存取 resp.text／resp.json()（Telegram 200 判定 ok 除外）與
    脫敏器，故未知伺服器原文不可能經訊息或 message_sink 寫入呼叫端的
    持久 log；實際收到的 HTTP 狀態碼另行記錄在 result.http_statuses
    （``{'line': int, 'telegram': int}``，僅在確實取得 HTTP 回應且其
    狀態碼為 plain int 時有項目，非 plain int 狀態碼直接判該管道失敗、
    不記錄，Email 不記錄）。正規化在呼叫任何 provider／send_gate 之前
    完成，不額外觸發呼叫。
    """
    # 先正規化、再建立結果與呼叫 provider：型別先行（type(...) is str）
    # 才比對值，敵意物件的 __eq__（永遠 True／拋例外）根本不會被觸發；
    # 只有 plain str 的精確 'masked_body' 啟用 masked，其餘一律 degrade
    # 為 'status'（不拋例外、零 provider／gate 呼叫）。
    http_error_detail = (
        HTTP_ERROR_DETAIL_MASKED_BODY
        if type(http_error_detail) is str and http_error_detail == HTTP_ERROR_DETAIL_MASKED_BODY
        else HTTP_ERROR_DETAIL_STATUS)
    result = NotificationResult()
    if message_sink is not None:
        result._message_sink = message_sink
    if event_sink is not None:
        result._event_sink = event_sink

    cfg = _call_provider(cfg_provider, result)
    if cfg is None:
        result.config_unavailable = True
        _emit(result, 'error', '通知設定無法使用（config 無法載入、已刪除或內容無效），本次不發送任何通知',
              event={'channel': 'config', 'outcome': 'unavailable', 'reason': 'provider_unavailable'})
        return result
    status = _send_line(cfg, text, result, send_gate, http_error_detail=http_error_detail, rich=rich)
    if status is _BLOCKED:
        result.stopped_early = True
        return result
    result.line = status

    cfg = _call_provider(cfg_provider, result)
    if cfg is None:
        result.stopped_early = True
        _emit(result, 'warning', _stopped_early_message(result),
              event={'channel': 'config', 'outcome': 'stopped', 'reason': 'provider_unavailable'})
        return result
    status = _send_email(cfg, text, subject, result, send_gate, rich=rich)
    if status is _BLOCKED:
        result.stopped_early = True
        return result
    result.email = status

    cfg = _call_provider(cfg_provider, result)
    if cfg is None:
        result.stopped_early = True
        _emit(result, 'warning', _stopped_early_message(result),
              event={'channel': 'config', 'outcome': 'stopped', 'reason': 'provider_unavailable'})
        return result
    status = _send_telegram(cfg, text, result, send_gate, http_error_detail=http_error_detail, rich=rich)
    if status is _BLOCKED:
        result.stopped_early = True
        return result
    result.telegram = status

    return result
