"""12-24 issue #86：BOSS 登录失效、要求验证、一般风险提示记成一次“账号异常”，恢复后低速到次日 24 点；7 天内再发生停到第 3 天。"""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from cloakup import access, account_incident as ai
from cloakup.storage import Database


def at(text):
    return datetime.strptime(text, '%Y-%m-%d %H:%M').replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path)


def _closed(db, seen, done):
    ai.note(db, 'login_required', now=at(seen)); ai.resumed(db, at(done)); return ai.close(db, at(done), now=at(done))


def test_the_same_incident_is_counted_once_until_the_first_round_after_resume_finishes(db):
    first = ai.note(db, 'login_required', now=at('2026-12-23 11:00'))
    assert first['fresh'] and first['count'] == 1
    assert not ai.note(db, 'verification_required', now=at('2026-12-23 11:20'))['fresh']
    ai.resumed(db, at('2026-12-23 12:00'))
    # 点早了：恢复后又看到登录页，仍是同一次，也不开始低速计时。
    again = ai.note(db, 'login_required', now=at('2026-12-23 12:01'))
    assert not again['fresh'] and again['count'] == 1 and ai.cooldown_until(db) is None
    assert ai.close(db, at('2026-12-23 12:05'), now=at('2026-12-23 12:05')) is None
    assert ai.current(db)['open'] and not ai.current(db).get('low_speed_until')


def test_low_speed_lasts_until_the_end_of_the_next_day_and_survives_a_restart(db, tmp_path):
    done = _closed(db, '2026-12-23 11:00', '2026-12-23 15:30')
    assert done['low_speed_until'] == at('2026-12-25 00:00')
    again = Database(tmp_path)
    assert ai.limited(again, at('2026-12-24 23:59')) and not ai.limited(again, at('2026-12-25 00:00'))
    # 之后恢复另一个任务不重新计时。
    ai.resumed(again, at('2026-12-24 10:00'))
    assert ai.close(again, at('2026-12-24 10:05'), now=at('2026-12-24 10:05')) is None
    assert ai.current(again)['low_speed_until'] == at('2026-12-25 00:00')


def test_a_round_started_before_the_resume_does_not_close_the_incident(db):
    ai.note(db, 'login_required', now=at('2026-12-23 11:00')); ai.resumed(db, at('2026-12-23 12:00'))
    assert ai.limited(db, at('2026-12-23 12:00'))
    assert ai.close(db, at('2026-12-23 11:59'), now=at('2026-12-23 12:03')) is None
    assert ai.close(db, at('2026-12-23 12:01'), now=at('2026-12-23 12:03'))


@pytest.mark.parametrize('second,cooling', [('2026-12-29 10:59', True), ('2026-12-30 11:01', False)])
def test_a_second_incident_within_seven_days_cools_down_until_the_fourth_day(db, second, cooling):
    _closed(db, '2026-12-23 11:00', '2026-12-23 15:30')
    doc = ai.note(db, 'platform_risk', now=at(second))
    assert doc['fresh'] and doc['count'] == 2
    assert ai.cooldown_until(db) == (at('2027-01-02 00:00') if cooling else None)
    end = access.cooldown_end(db, at(second))
    assert end == ai.cooldown_until(db)
    if cooling:
        text = access.cooldown_text(end)
        assert '7 天内第二次' in text and '反自动化' not in text and '1月1日 24 点' in text and '1月2日 0 点' in text
        assert access.cooldown_end(db, at('2027-01-02 00:00')) is None
        assert access.cooldown_end(db, at(second), platform='liepin') is None


def test_hard_risk_and_pre_release_pauses_open_low_speed_but_do_not_count(db):
    ai.note(db, 'platform_risk', now=at('2026-12-23 11:00'), counted=False)
    ai.resumed(db, at('2026-12-27 09:00'))
    assert ai.close(db, at('2026-12-27 09:01'), now=at('2026-12-27 09:02'))['low_speed_until'] == at('2026-12-29 00:00')
    assert ai.note(db, 'login_required', now=at('2026-12-28 10:00'))['count'] == 1 and ai.cooldown_until(db) is None


def test_hard_risk_during_low_speed_restarts_low_speed_after_its_own_cooldown(db):
    _closed(db, '2026-12-23 11:00', '2026-12-23 15:30')
    doc = ai.note(db, 'platform_risk', now=at('2026-12-24 10:00'), counted=False)
    assert doc['open'] and doc['count'] == 1 and ai.cooldown_until(db) is None
    assert ai.limited(db, at('2026-12-26 10:00'))


def test_access_notices_have_their_own_level():
    assert [access.risk_level(n) for n in access.ACCESS_NOTICES] == ['access', 'access']
    assert access.ACCESS_NOTICES == {'登录失效': 'login_required', '要求人工验证': 'verification_required'}
    assert '登录失效' in str(access.PlatformRiskNotice('登录失效')) and '风险提示' not in str(access.PlatformRiskNotice('登录失效'))
    assert str(access.PlatformRiskNotice('操作过于频繁')) == '平台出现风险提示：操作过于频繁'


def test_an_environment_that_never_logged_in_is_recognised(db):
    assert not ai.ever_logged_in(db)
    db.put('case', 'l', {'id': 'l', 'platform': 'liepin', 'candidates': {'x': {'conversation': {'chat_id': '1'}}}})
    assert not ai.ever_logged_in(db)
    db.put('case', 'b', {'id': 'b', 'candidates': {'x': {'outbox': [{'status': 'sent'}]}}})
    assert ai.ever_logged_in(db)
    db.put('account_handover', 'h1', {'id': 'h1', 'platform': 'boss', 'state': 'waiting_login'})
    db.put('account_handover_current', 'boss', {'id': 'h1'})
    assert not ai.ever_logged_in(db)
