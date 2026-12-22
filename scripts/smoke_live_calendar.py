"""Run inside the built image with --network none, never contact a supplier."""

from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import requests

from backend.calendar import Criteria
from backend.database import migrate
from scripts.live_calendar import capture


def main():
    month = date(2027, 3, 1)
    cells = []
    for offset in range(61):
        day = month + timedelta(days=offset)
        label = f"Choose {day.year}年{day.month}月{day.day}日 星期{'一二三四五六日'[day.weekday()]}"
        cells.append(f'<div role="gridcell" aria-label="{label}">{day.day} 7,200</div>')
    page = """
    <main>
      <label><input type="radio" style="width:0;height:0"><span>單程</span></label>
      <label>出發地<input value="SPK 札幌"></label>
      <label>目的地<input id="dest"></label>
      <ul><li onclick="document.querySelector('#dest').value='TPE 台北(任何)'">台北(任何)</li></ul>
      <label>日期<input onclick="document.querySelector('dialog').showModal();
        setTimeout(()=>document.querySelectorAll('[role=gridcell]').forEach(cell=>{
          cell.innerText=cell.innerText.replace('7,200','6,314')
        }),1100)"></label>
      <p>人數 1 成人・0 孩童・0 嬰兒</p>
      <button>航空公司偏好</button><button>艙等</button>
      <label><span>直飛</span><input type="checkbox" style="width:0;height:0"></label>
      <dialog aria-label="Choose Date"><span>幣別：TWD，每位成人票價</span>
    """ + "".join(cells) + "</dialog></main>"
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    response._content = page.encode()
    response._content_consumed = True
    with TemporaryDirectory() as tmp, patch.object(requests.Session, "request", return_value=response) as send:
        root = Path(tmp)
        migrate(root / "monitor.sqlite3")
        spec = Criteria(origin="SPK", destination="TPE", direct_only=True)
        result, count = capture(root, spec, month)
        assert count == send.call_count == 1
        assert result.criteria == spec and not result.verified
        assert len(result.days) == 61 and all(row.price_minor == 631400 for row in result.days)


if __name__ == "__main__":
    main()
