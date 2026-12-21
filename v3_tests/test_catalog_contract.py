from copy import deepcopy

import pytest

from backend.catalog import validate_catalog
from v3_tests.test_scoped_round import task_spec


def test_catalog_sorts_deduplicates_and_keeps_equal_prices():
    spec = task_spec()
    a = {'source': 'Ct', 'price_minor': 100, 'baggage_code': 1}
    b = {'source': 'Ct', 'price_minor': 100, 'baggage_code': 3}
    c = {'source': 'Ct', 'price_minor': 200}
    result = validate_catalog({'offers': [c, b, a, a], 'truncated': True}, 'Ct', spec, '2030-01-01')
    assert result == {'offers': [a, b, c], 'truncated': True}


@pytest.mark.parametrize('mutation', ['source', 'secret', 'flight', 'truncated', 'overflow'])
def test_invalid_catalog_is_rejected(mutation):
    value = {'offers': [{'source': 'Ct', 'price_minor': 100}], 'truncated': False}
    if mutation == 'source':
        value['offers'][0]['source'] = 'EzTravel'
    elif mutation == 'secret':
        value['offers'][0]['routeSearchToken'] = 'secret'
    elif mutation == 'flight':
        value['offers'][0]['flight'] = {'airline': 'secret-token'}
    elif mutation == 'truncated':
        value['truncated'] = 1
    else:
        value['offers'] *= 501
    with pytest.raises(ValueError):
        validate_catalog(value, 'Ct', task_spec(), '2030-01-01')


def test_itinerary_checks_search_and_retains_opposite_scope():
    from v3_tests.test_itinerary_contract import LEG, NEXT

    spec = task_spec(retain_connecting=True, direct_only=True).model_copy(update={'origin': 'TPE', 'destination': 'SPK'})
    offer = {'source': 'Ct', 'price_minor': 100,
             'itinerary': {'kind': 'connecting', 'legs': [LEG, NEXT]}}
    catalog = {'offers': [offer], 'truncated': False}
    assert validate_catalog(catalog, 'Ct', spec, '2027-01-25')['offers'] == [offer]
    for modified_spec, day in [(spec, '2027-01-26'),
                               (spec.model_copy(update={'destination': 'KIX'}), '2027-01-25'),
                               (spec.model_copy(update={'retain_connecting': False}), '2027-01-25')]:
        with pytest.raises(ValueError):
            validate_catalog(deepcopy(catalog), 'Ct', modified_spec, day)


def test_scoped_catalog_requires_evidence_and_task_accepts_source():
    value = {'offers': [{'source': 'Ct', 'price_minor': 1}], 'truncated': False}
    with pytest.raises(ValueError):
        validate_catalog(value, 'Ct', task_spec(retain_connecting=True), '2030-01-01')
    with pytest.raises(ValueError):
        validate_catalog(value, 'Ct', task_spec(sources=('EzTravel',)), '2030-01-01')
    calendar = task_spec().model_copy(update={'mode': 'calendar'})
    with pytest.raises(ValueError):
        validate_catalog(value, 'Ct', calendar, '2030-01-01')
