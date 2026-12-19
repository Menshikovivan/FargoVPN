"""Speed is a saved inter-server report. No transfers and no real accounts."""
import sqlite3
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from test_pay01_handler import app


NOW = 1900000000
FUTURE = 4000000000000
LABEL = "Проверить скорость VPN"


def measured():
    return dict(state="ok", measured_at=NOW, nodes=[
        dict(key=key, label="hidden.example.com", to_exit_mbps=91.2, to_moscow_mbps=37.6)
        for key in ("by","lv","de")
    ])


@pytest.fixture
def report(app,monkeypatch):
    main,run = app
    speed = main.bot_speed
    con = sqlite3.connect(":memory:",check_same_thread=False)
    con.executescript("""
        CREATE TABLE users(tg_id INTEGER PRIMARY KEY,email,uuid,sub_id,expiry_time,registration_status,enable);
        CREATE TABLE telegram_profile_links(telegram_id INTEGER PRIMARY KEY,profile_tg_id INTEGER);
        INSERT INTO users VALUES (1,'demo','demo-key','demo-sub',4000000000000,'active',1);
        INSERT INTO users VALUES (2,NULL,NULL,NULL,0,'active',1),(3,NULL,NULL,NULL,0,'active',1),
                                 (4,NULL,NULL,NULL,0,'active',1),(5,NULL,NULL,NULL,0,'active',1);
        INSERT INTO telegram_profile_links VALUES (2,1),(3,1),(4,1);
    """)
    local = dict(tg_id=1,email="demo",uuid="demo-key",sub_id="demo-sub",expiry_time=FUTURE,
                 registration_status="active",enable=True)
    remote = dict(local)
    reader = Mock(return_value=measured())
    lookup = Mock(return_value={"client":{"enable":True},"normalized":remote})
    monkeypatch.setitem(sys.modules,"services.speed_report",NS(latest=reader))
    monkeypatch.setattr(speed,"db",NS(connect=lambda *a,**k:con))
    monkeypatch.setattr(speed,"time",NS(time=lambda:NOW))
    monkeypatch.setattr(speed,"xui_api",NS(get_client_record_sync=lookup))
    monkeypatch.setattr(main,"new_year_greeting",lambda:False)
    monkeypatch.setattr(main,"get_personal_cabinet_url",lambda *a,**k:"")
    monkeypatch.setattr(main.holiday_ui,"offer",lambda _: "")
    monkeypatch.setattr(main,"get_client_from_panel",AsyncMock(return_value=remote))
    monkeypatch.setattr(main,"safe_callback_answer",AsyncMock(return_value=True))
    monkeypatch.setattr(main,"send_home",AsyncMock())
    state=AsyncMock()
    def menu(actor=1):
        keyboard=run(main.get_user_menu_async(actor, local))
        return [row for row in keyboard.inline_keyboard if any(b.callback_data=="menu:speed" for b in row)]
    def tap(actor=1,chat="private",data="menu:speed"):
        message=NS(chat=NS(type=chat,id=actor),answer=AsyncMock())
        call=NS(message=message,from_user=NS(id=actor,username=None,full_name="Demo"),data=data)
        run(main.dynamic_user_menu(call,state))
        return message.answer.await_args
    try:
        yield NS(menu=menu,tap=tap,reader=reader,con=con,local=local,remote=remote,speed=speed,lookup=lookup,main=main,state=state)
    finally:
        con.close()


@pytest.mark.parametrize("expiry", [FUTURE,0])
def test_speed_owner_family_vip_and_back(report,expiry):
    r=report
    r.con.execute("UPDATE users SET expiry_time=? WHERE tg_id=1",(expiry,))
    r.local.update(expiry_time=expiry)
    r.remote.update(expiry_time=expiry)
    for actor in (1,2,3,4):
        rows=r.menu(actor)
        assert len(rows)==len(rows[0])==1 and rows[0][0].text==LABEL
        sent=r.tap(actor)
        text=sent.args[0]
        assert all(v in text for v in ("Беларусь","Латвия","Германия","Из Москвы · 91,2","В Москву · 37,6",
                                        "8 МиБ","17.03.2030 22:46","Екатеринбург","между серверами",
                                        "скорость на вашем устройстве может отличаться"))
        assert "hidden.example.com" not in text
        back=sent.kwargs["reply_markup"].inline_keyboard[0][0]
        assert "Назад" in back.text and back.callback_data=="menu:home"
    assert r.reader.call_count==r.lookup.call_count==4
    r.state.clear.assert_not_awaited()
    r.tap(data="menu:home")
    r.main.send_home.assert_awaited_once()


@pytest.mark.parametrize("change", [{"enable":False},{"expiry_time":-100},{"expiry_time":NOW*1000},
                                     {"expiry_time":None},{"expiry_snapshot_stale":True},
                                     {"tg_id":8},{"uuid":"different"},{"sub_id":"different"}])
def test_stale_button_never_grants_current_access(report,change):
    r=report
    assert r.menu(3)
    r.remote.update(change)
    assert not r.menu(3)
    assert r.tap(3).args[0]==r.speed.DENIED
    r.reader.assert_not_called()


def test_membership_revoked_between_lookup_and_render(report):
    r=report
    assert r.menu(2)
    def unlink(_):
        r.con.execute("DELETE FROM telegram_profile_links WHERE telegram_id=2")
        return {"client":{"enable":True},"normalized":r.remote}
    r.lookup.side_effect=unlink
    assert r.tap(2).args[0]==r.speed.DENIED
    assert not r.menu(2)
    r.reader.assert_not_called()


def test_shell_banned_removed_missing_card_and_group_cannot_request_report(report):
    r=report
    assert not r.menu(5)
    assert r.tap(5).args[0]==r.speed.DENIED
    r.con.execute("UPDATE users SET registration_status='banned' WHERE tg_id=2")
    assert not r.menu(2)
    assert r.tap(2).args[0]==r.speed.DENIED
    assert r.tap(1,chat="group") is None
    r.lookup.assert_not_called()
    r.lookup.side_effect=TimeoutError("do not echo")
    assert r.tap().args[0]==r.speed.DENIED
    r.reader.assert_not_called()


@pytest.mark.parametrize("state,age,expected",[
    ("off",1,"отключены"),("unavailable",1,"пока нет"),("stale",1,"старше часа"),
    ("ok",3601,"старше часа"),("partial",3601,"старше часа"),("ok",-10,"пока нет"),
])
def test_unusable_results_do_not_leak_old_measurements(report,state,age,expected):
    report.reader.return_value={**measured(),"state":state,"measured_at":NOW-age}
    text=report.tap().args[0]
    assert expected in text and "Мбит/с" not in text


def test_partial_saved_read_at_one_hour_and_festive_menu(report,monkeypatch):
    r=report
    monkeypatch.setattr(r.main,"new_year_greeting",lambda:True)
    monkeypatch.setattr(r.main.holiday_ui,"offer",lambda _: "vip")
    assert r.menu(2)
    node={**measured()["nodes"][0],"to_moscow_mbps":None}
    r.reader.return_value=dict(state="partial",nodes=[node],measured_at=NOW-3600)
    text=r.tap(2).args[0]
    assert "Часть направлений" in text and "91,2" in text and text.count("нет данных")==5
    r.reader.side_effect=OSError("hidden.example.com")
    assert r.tap(2).args[0]==r.speed.UNAVAILABLE
