"""Real PostgreSQL regressions. Only run against an explicitly disposable test DB."""
from __future__ import annotations
import importlib.util
import os
from pathlib import Path
import secrets
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import pytest

DSN = os.getenv('FARGOVPN_TEST_BILLING_DSN')
pytestmark = pytest.mark.skipif(not DSN, reason='requires explicit disposable PostgreSQL billing DSN')

@pytest.fixture(scope='module')
def app():
    root = Path(os.getenv('FARGOVPN_BILLING_APP', str(Path(__file__).resolve().parents[1] / 'app'))).resolve()
    original_path = list(sys.path)
    original_dsn = os.environ.get('FARGOVPN_DATABASE_URL')
    original_config = sys.modules.get('config')
    def belongs(module):
        filename = getattr(module, '__file__', None)
        paths = [filename] if filename else list(getattr(module, '__path__', []))
        return any(Path(path).resolve().is_relative_to(root) for path in paths if path)
    # Other tests deliberately import app modules with tiny config/DB doubles.
    # Load a fresh complete graph, then restore those exact module objects so
    # this opt-in integration suite does not alter test order or their globals.
    saved_modules = {name: module for name, module in list(sys.modules.items()) if belongs(module)}
    for name in saved_modules:
        sys.modules.pop(name, None)
    sys.path.insert(0, str(root))
    db = None
    try:
        spec = importlib.util.spec_from_file_location('config', root/'config.example.py')
        config = importlib.util.module_from_spec(spec)
        sys.modules['config'] = config
        spec.loader.exec_module(config)
        config.PAYMENT_PRICE = 200
        config.SUBSCRIPTION_DAYS = 30
        config.DB_PATH = 'disposable-billing-regression'
        os.environ['FARGOVPN_DATABASE_URL'] = DSN
        import db, init_db
        init_db.migrate()
        from services import billing, subscriptions, receipt_ocr, payment_submission, xui_api
        import referral_rewards, identity_migration
        yield locals()
    finally:
        if db is not None and db._ENGINE is not None:
            db._ENGINE.dispose()
        for name, module in list(sys.modules.items()):
            if belongs(module):
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)
        if original_config is None:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = original_config
        if original_dsn is None:
            os.environ.pop('FARGOVPN_DATABASE_URL', None)
        else:
            os.environ['FARGOVPN_DATABASE_URL'] = original_dsn
        sys.path[:] = original_path

@pytest.fixture
def sample(app):
    db = app['db']
    base = 542000000 + secrets.randbelow(1000000) * 10
    ids = list(range(base, base+8))
    def sql(query, params=()):
        with db.connect() as c:
            cur=c.execute(query,params)
            return cur.fetchall() if query.lstrip().upper().startswith('SELECT') else None
    with db.connect() as c:
        for identity in ids:
            c.execute("INSERT INTO users(tg_id,registration_status,username) VALUES(?,'active',?)",(identity,'synthetic-'+str(identity)))
    yield ids,sql
    with db.connect() as c:
        placeholders=','.join('?' for _ in ids)
        for table, column in [('referral_rewards','referred_tg_id'),('payments','tg_id'),('user_events','tg_id'),('user_message_state','tg_id')]:
            c.execute(f'DELETE FROM {table} WHERE {column} IN ({placeholders})',ids)
        c.execute(f'DELETE FROM users WHERE tg_id IN ({placeholders})',ids)

def test_existing_shell_self_map_accepts_invitation(app,sample):
    ids,sql=sample;b=app['billing'];owner,member=ids[:2]
    sql('INSERT INTO telegram_profile_links(telegram_id,profile_tg_id) VALUES(?,?)',(member,member))
    token=b.create_profile_link_request_sync(owner)
    assert b.approve_profile_link_sync(token,member)==owner
    assert b.profile_owner(member)==owner
    assert b.expected_payment_amount(member)==400
    assert len(b.profile_accounts(owner))==2
    for member, amount in zip(ids[2:4], (600,800)):
        assert b.approve_profile_link_sync(b.create_profile_link_request_sync(owner),member)==owner
        assert b.expected_payment_amount(owner)==amount
    sql('UPDATE users SET custom_payment_price=777 WHERE tg_id=?',(owner,))
    assert b.expected_payment_amount(owner)==777
    sql('UPDATE users SET custom_payment_price=0 WHERE tg_id=?',(owner,))
    assert b.expected_payment_amount(owner)==0

def test_concurrent_family_cap_includes_owner_without_selfmap(app,sample):
    ids,sql=sample;b=app['billing'];owner=ids[0]
    tokens=[b.create_profile_link_request_sync(owner) for _ in range(4)]
    def accept(pair):
        try: b.approve_profile_link_sync(*pair);return True
        except ValueError:return False
    with ThreadPoolExecutor(4) as pool:
        result=list(pool.map(accept,zip(tokens,ids[1:5])))
    assert sum(result)==3,result
    assert b.linked_count(owner)==4
    assert b.expected_payment_amount(owner)==800
    assert len(b.profile_accounts(owner))==4

def test_deleted_member_does_not_bill_and_rekey_preserves_family(app,sample):
    ids,sql=sample;b=app['billing'];owner,member,newid=ids[:3]
    sql('DELETE FROM users WHERE tg_id=?',(newid,))
    sql('INSERT INTO telegram_profile_links(telegram_id,profile_tg_id) VALUES(?,?),(?,?)',(owner,owner,member,owner))
    sql('UPDATE users SET tg_id=? WHERE tg_id=?',(newid,owner))
    ids[0]=newid
    assert b.profile_owner(member)==newid
    assert b.profile_owner(newid)==newid
    sql('DELETE FROM users WHERE tg_id=?',(member,))
    assert b.linked_count(newid)==1
    assert b.expected_payment_amount(newid)==200

def test_merge_refuses_business_conflict_before_data_loss(app,sample):
    ids,sql=sample;m=app['identity_migration'];left,right=ids[:2]
    sql("UPDATE users SET uuid='same-synthetic',notes=CASE WHEN tg_id=? THEN 'left comment' ELSE 'right comment' END WHERE tg_id IN (?,?)",(left,left,right))
    with pytest.raises(m.IdentityImportError,match='Конфликт'):
        m.rebind_local_identity(left,right,None,overwrite_positive=True)
    assert len(sql('SELECT tg_id FROM users WHERE tg_id IN (?,?)',(left,right)))==2

def test_merge_preserves_single_family(app,sample):
    ids,sql=sample;m=app['identity_migration'];left,right,member=ids[:3]
    sql("UPDATE users SET uuid='same-synthetic' WHERE tg_id IN (?,?)",(left,right))
    sql('INSERT INTO telegram_profile_links(telegram_id,profile_tg_id) VALUES(?,?),(?,?),(?,?)',(left,left,right,right,member,left))
    m.rebind_local_identity(left,right,None,overwrite_positive=True)
    assert app['billing'].profile_owner(member)==right
    assert app['billing'].linked_count(right)==2

def test_atomic_receipt_reservation_pending_and_winner_retry(app,sample,monkeypatch):
    ids,sql=sample;r=app['receipt_ocr'];submission=app['payment_submission']
    pids=[submission.submit_receipt_sync(i,'synthetic','file',200,'test-'+secrets.token_hex(16),'synthetic')[0] for i in ids[:4]]
    # Real receipt parsing is replaced at the external OCR boundary only.
    analysis=r.analyze_receipt(b'not-an-image', receiver='synthetic',phone='',minimum_amount=200,ocr_text='synthetic',check_name=False,check_phone=False,check_date=False,check_status=False)
    fingerprint=secrets.token_hex(32)
    analysis=replace(analysis,file_sha256=fingerprint,text_sha256=fingerprint,perceptual_hash='',passed=True,status='passed',reasons=(),amount=200.0)
    monkeypatch.setattr(r,'analyze_receipt',lambda *a,**k:analysis)
    barrier=threading.Barrier(4)
    def run(pid):
        barrier.wait(timeout=10)
        return r.analyze_payment_receipt('synthetic',pid,b'synthetic')
    with ThreadPoolExecutor(4) as pool:
        results=list(pool.map(run,pids))
    winners=[pid for pid,result in zip(pids,results) if result.passed]
    assert len(winners)==1,[a.status for a in results]
    assert r.analyze_payment_receipt('synthetic',winners[0],b'synthetic').passed
    loser=next(pid for pid in pids if pid!=winners[0])
    calls=[]
    monkeypatch.setattr(app['subscriptions'],'ensure_subscription_sync',lambda *a,**k:calls.append(a))
    decision=app['subscriptions'].approve_payment_sync(loser,'test',30)
    assert not decision.success
    assert not calls

def test_parallel_referrals_add_every_bonus_and_ambiguous_retry_stops(app,sample,monkeypatch):
    ids,sql=sample;r=app['referral_rewards'];owner=ids[0];day=86400000
    sql("UPDATE users SET email='synthetic-owner' WHERE tg_id=?",(owner,))
    for referred in ids[1:4]:sql('UPDATE users SET referred_by_tg_id=? WHERE tg_id=?',(owner,referred))
    initial=int(time.time()*1000)+100*day;expiry=[initial]
    def get(email):
        value=expiry[0];time.sleep(.03)
        return {'client':{'expiryTime':value},'normalized':{'expiry_time':value}}
    def update(email,changes,record=None):time.sleep(.03);expiry[0]=changes['expiryTime']
    monkeypatch.setattr(r,'get_client_record_sync',get);monkeypatch.setattr(r,'update_client_sync',update)
    with ThreadPoolExecutor(2) as pool:results=list(pool.map(lambda i:r.apply_referral_reward(i),ids[1:3]))
    assert all(result['status']=='granted' for result in results),results
    assert expiry[0]==initial+20*day
    # Simulate remote update accepted, response lost. A later paid renewal must
    # not be counted as proof that this reward was granted on an automatic retry.
    def ambiguous(*args,**kw):
        update(*args,**kw);raise TimeoutError('synthetic response lost')
    monkeypatch.setattr(r,'update_client_sync',ambiguous)
    r.apply_referral_reward(ids[3])
    before=expiry[0]+30*day;expiry[0]=before
    monkeypatch.setattr(r,'update_client_sync',lambda *a,**k:pytest.fail('ambiguous reward retried'))
    result=r.apply_referral_reward(ids[3])
    assert result['status']=='reconcile',result
    assert expiry[0]==before

def test_purchased_duration_snapshot_used_on_approval(app,sample,monkeypatch):
    ids,sql=sample;s=app['subscriptions'];submission=app['payment_submission']
    pid,_=submission.submit_receipt_sync(ids[0],'synthetic','file',200,'test-'+secrets.token_hex(16),'synthetic',purchased_days=45)
    seen=[]
    def provision(tg,username,days,db_path,**_):
        seen.append(days)
        return s.SubscriptionResult(tg,username,'synthetic','uuid','sub',123456,True)
    monkeypatch.setattr(s,'ensure_subscription_sync',provision)
    monkeypatch.setattr(app['referral_rewards'],'apply_referral_reward',lambda *a,**k:{'status':'not_eligible'})
    assert s.approve_payment_sync(pid,'synthetic',days=7).success
    assert seen==[45]

def test_unlimited_cannot_be_shortened_by_ordinary_renewal(app,monkeypatch):
    x=app['xui_api'];updates=[]
    monkeypatch.setattr(x,'get_client_record_sync',lambda *a,**k:{'client':{'expiryTime':0},'normalized':{'expiry_time':0}})
    monkeypatch.setattr(x,'update_client_sync',lambda *a,**k:updates.append(a))
    with pytest.raises(ValueError,match='Бессроч'):
        x.extend_client_sync('synthetic',30)
    assert updates==[]



def test_referral_lookup_after_concurrent_payments_never_runs_ddl(app, sample):
    from sqlalchemy import event

    ids, sql = sample
    engine = app["db"].engine()
    ddl = []

    def trace(conn, cursor, statement, params, ctxt, executemany):
        if statement.strip().split()[0].upper() in {"CREATE", "ALTER", "DROP", "TRUNCATE"}:
            ddl.append(statement.split()[0])
            raise AssertionError("Unexpected migration inside referral processing")

    event.listen(engine, "before_cursor_execute", trace)
    rewards = app["referral_rewards"]
    try:
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(rewards.apply_referral_reward, ids[:2]))
        assert all(result["status"] == "not_eligible" for result in results)
        assert not rewards.register_referral_if_needed(ids[0])
        assert rewards.referral_stats(ids[0])["rewards"] == 0
        assert not ddl
    finally:
        event.remove(engine, "before_cursor_execute", trace)


@pytest.mark.parametrize("delta", [30, -1])
def test_manual_and_paid_adjustment_share_owner_lock(app, sample, monkeypatch, delta):
    ids, sql = sample
    owner = ids[0]
    service, api = app["subscriptions"], app["xui_api"]
    day = 86_400_000
    start = int(time.time() * 1000) + 60 * day
    email = "demo-" + str(owner)
    sql("UPDATE users SET email=?,uuid='demo-id',sub_id='demo-sub',expiry_time=? WHERE tg_id=?",
        (email, start, owner))
    user = service.get_user_by_tg_id(owner)
    payment, created = app["payment_submission"].submit_receipt_sync(
        owner, "demo", secrets.token_hex(16), 200, secrets.token_hex(16), "synthetic",
    )
    assert created
    panel = dict(email=email, uuid="demo-id", subId="demo-sub", expiryTime=start,
                 tgId=owner, enable=True, comment="", totalGB=5, limitIp=3, security="auto", reset=0)
    in_manual, release = threading.Event(), threading.Event()
    writes = []

    def request(method, path, body=None):
        if method == "GET":
            return {"obj": {"client": dict(panel), "inboundIds": [1]}}
        writes.append(body["expiryTime"])
        if len(writes) == 1:
            in_manual.set()
            assert release.wait(5)
        panel.update(expiryTime=body["expiryTime"], enable=body["enable"])
        return {"success": True}

    monkeypatch.setattr(api, "request_json_sync", request)
    monkeypatch.setattr(service, "fetch_snapshot_sync", lambda **kw: {
        "by_email": {email: api.normalize_client(dict(panel))}
    })
    with ThreadPoolExecutor(2) as pool:
        manual = pool.submit(service.adjust_subscription_days_sync, owner, delta, expected_user=user)
        try:
            assert in_manual.wait(5)
            assert not sql("SELECT pg_try_advisory_xact_lock(hashtextextended(?,0))", (str(owner),))[0][0]
            paid = pool.submit(service.approve_payment_sync, payment, "demo")
        finally:
            release.set()
        assert manual.result()["expiry_time"] == start + delta * day
        assert paid.result().success
    expected = start + (30 + delta) * day
    assert writes == [start + delta * day, expected]
    assert service.get_user_by_tg_id(owner)["expiry_time"] == panel["expiryTime"] == expected


def test_paid_renewal_and_referral_share_subscription_lock(app,sample,monkeypatch):
    ids,sql=sample;s=app['subscriptions'];r=app['referral_rewards'];owner,referred=ids[:2];day=86400000
    initial=int(time.time()*1000)+100*day;expiry=[initial]
    email='synthetic-'+str(owner)
    sql("UPDATE users SET email=?,uuid='synthetic-uuid',expiry_time=? WHERE tg_id=?",(email,initial,owner))
    sql('UPDATE users SET referred_by_tg_id=? WHERE tg_id=?',(owner,referred))
    def normalized():return {'email':email,'uuid':'synthetic-uuid','expiry_time':expiry[0],'enable':True,'sub_id':'synthetic-sub'}
    def get(*a,**k):
        value=expiry[0];time.sleep(.03)
        return {'client':{'expiryTime':value},'normalized':normalized()}
    def extend(email,days,tg_id=None,*,before_write=None,expected_profile=None):
        assert expected_profile["uuid"] == "synthetic-uuid"
        value=expiry[0];time.sleep(.08);expiry[0]=value+days*day
        return normalized()
    monkeypatch.setattr(s,'_candidate_for_subscription',lambda *a,**k:normalized())
    monkeypatch.setattr(s,'extend_client_sync',extend)
    monkeypatch.setattr(r,'get_client_record_sync',get)
    monkeypatch.setattr(r,'update_client_sync',lambda email,changes,record=None:expiry.__setitem__(0,changes['expiryTime']))
    with ThreadPoolExecutor(2) as pool:
        paid=pool.submit(s.ensure_subscription_sync,owner,None,30)
        bonus=pool.submit(r.apply_referral_reward,referred)
        assert paid.result().expiry_time>=initial+30*day
        assert bonus.result()['status']=='granted'
    assert expiry[0]==initial+40*day


def test_remote_comment_does_not_overwrite_local_notes(app,sample):
    ids,sql=sample;s=app['subscriptions'];owner=ids[0]
    sql("UPDATE users SET notes='local operator comment' WHERE tg_id=?",(owner,))
    value=s._upsert_user(owner,'synthetic',{'email':'synthetic-'+str(owner),'uuid':'synthetic-uuid','expiry_time':123456,'comment':'remote panel comment'})
    assert value['notes']=='local operator comment'
    assert value['remote_comment']=='remote panel comment'


def test_pending_payment_then_family_join_stays_pending_for_review(app,sample,monkeypatch):
    ids,sql=sample;b=app['billing'];s=app['subscriptions'];owner,member=ids[:2]
    pid,_=app['payment_submission'].submit_receipt_sync(member,'synthetic','file',200,'test-'+secrets.token_hex(16),'synthetic')
    token=b.create_profile_link_request_sync(owner)
    assert b.approve_profile_link_sync(token,member)==owner
    calls=[]
    def provision(tg,username,days,db_path,**_):
        calls.append(tg)
        return s.SubscriptionResult(tg,username,'synthetic','uuid','sub',123456,True)
    monkeypatch.setattr(s,'ensure_subscription_sync',provision)
    decision=s.approve_payment_sync(pid,'synthetic')
    assert not decision.success and 'ручная сверка' in decision.message
    assert not calls
    row=sql('SELECT status,tg_id,expected_amount,last_error FROM payments WHERE id=?',(pid,))[0]
    assert tuple(row)[:3]==('pending',member,200)
    assert 'Доступ не выдавался' in row[3]


def test_family_amount_change_after_receipt_stays_pending_for_review(app,sample,monkeypatch):
    ids,sql=sample;b=app['billing'];s=app['subscriptions'];owner,member=ids[:2]
    pid,_=app['payment_submission'].submit_receipt_sync(owner,'synthetic','file',200,'test-'+secrets.token_hex(16),'synthetic')
    b.approve_profile_link_sync(b.create_profile_link_request_sync(owner),member)
    assert b.expected_payment_amount(owner)==400
    calls=[]
    def provision(tg,username,days,db_path,**_):
        calls.append(tg)
        return s.SubscriptionResult(tg,username,'synthetic','uuid','sub',123456,True)
    monkeypatch.setattr(s,'ensure_subscription_sync',provision)
    assert not s.approve_payment_sync(pid,'synthetic').success
    assert not calls
    row=sql('SELECT status,expected_amount FROM payments WHERE id=?',(pid,))[0]
    assert tuple(row)==('pending',200)


def test_family_join_cannot_race_in_flight_activation(app,sample,monkeypatch):
    ids,sql=sample;b=app['billing'];s=app['subscriptions'];owner,member=ids[:2]
    pid,_=app['payment_submission'].submit_receipt_sync(member,'synthetic','file',200,'test-'+secrets.token_hex(16),'synthetic')
    token=b.create_profile_link_request_sync(owner)
    started=threading.Event();release=threading.Event()
    def provision(tg,username,days,db_path,**_):
        started.set();assert release.wait(15)
        return s.SubscriptionResult(tg,username,'synthetic','uuid','sub',123456,True)
    monkeypatch.setattr(s,'ensure_subscription_sync',provision)
    monkeypatch.setattr(app['referral_rewards'],'apply_referral_reward',lambda *a,**k:{'status':'not_eligible'})
    with ThreadPoolExecutor(1) as pool:
        pending=pool.submit(s.approve_payment_sync,pid,'synthetic')
        try:
            assert started.wait(15)
            with pytest.raises(ValueError,match='обрабатывается'):
                b.approve_profile_link_sync(token,member)
            assert b.profile_owner(member)==member
        finally:release.set()
        assert pending.result().success


def test_persistent_purchase_quote_retains_changed_terms_and_receipt(app,sample,monkeypatch):
    ids, sql = sample
    payer, owner = ids[:2]
    submission = app["payment_submission"]
    quote = submission.open_purchase_quote_sync(payer, owner, 200, 30, "synthetic")
    assert submission.get_purchase_quote_sync(payer, "synthetic") == quote
    assert submission.open_purchase_quote_sync(payer, payer, 400, 31, "synthetic") == quote

    payment_id, created = submission.submit_quoted_receipt_sync(
        payer, quote["purchase_token"], "synthetic", "test-receipt", True, "synthetic", ocr_required=False,
    )
    assert created
    same_id, created = submission.submit_quoted_receipt_sync(
        payer, quote["purchase_token"], "synthetic", "test-receipt", True, "synthetic", ocr_required=False,
    )
    assert (same_id, created) == (payment_id, False)
    assert submission.get_purchase_quote_sync(payer, "synthetic", include_submitted=False) is None
    row = sql("SELECT tg_id,payer_tg_id,expected_amount,purchased_days,status,quote_needs_review FROM payments WHERE id=?",
              (payment_id,))[0]
    assert tuple(row) == (owner, payer, 200, 30, "pending", 1)
    subscriptions = app["subscriptions"]
    assert not subscriptions.approve_payment_sync(payment_id, "ocr:auto").success
    activated = []

    def apply_to_original_profile(tg_id, username, days, db_path, *, before_write):
        activated.append(tg_id)
        return subscriptions.SubscriptionResult(tg_id, username, "synthetic", "uuid", "sub", 1900000000000, True)

    monkeypatch.setattr(subscriptions, "ensure_subscription_sync", apply_to_original_profile)
    monkeypatch.setattr(app["referral_rewards"], "apply_referral_reward", lambda *a, **k: {"status": "not_eligible"})
    activated_result = subscriptions.approve_payment_sync(payment_id, "web", accept_original_quote=True)
    assert activated_result.success and activated_result.payer_tg_id == payer
    assert activated == [owner]

    replacement = submission.open_purchase_quote_sync(payer, payer, 400, 31, "synthetic")
    assert replacement["purchase_token"] != quote["purchase_token"]
    assert not submission.cancel_purchase_quote_sync(payer, quote["cancel_token"], "synthetic")
    assert submission.cancel_purchase_quote_sync(payer, replacement["cancel_token"], "synthetic")
    assert submission.get_purchase_quote_sync(payer, "synthetic") is None


def test_applied_renewal_can_be_reconciled_without_replay(app,sample,monkeypatch):
    ids, sql = sample
    owner = ids[0]
    s = app["subscriptions"]
    payment_id, _ = app["payment_submission"].submit_receipt_sync(
        owner, "synthetic", "test-receipt", 200, "test-"+secrets.token_hex(16), "synthetic",
    )
    expected = 1900000000000
    panel = {"email":"synthetic", "uuid":"synthetic-uuid", "sub_id":"synthetic-sub", "expiry_time":expected, "enable":True, "tg_id": owner}
    writes = []

    def timeout_after_write(tg_id, username, days, db_path, *, before_write):
        before_write(panel["email"], panel["uuid"], expected, False, (17,))
        writes.append(tg_id)
        raise TimeoutError("synthetic response lost")

    monkeypatch.setattr(s, "ensure_subscription_sync", timeout_after_write)
    monkeypatch.setattr(s, "get_client_record_sync", lambda _email: {"normalized": panel, "inbound_ids": [17]})
    monkeypatch.setattr(app["referral_rewards"], "apply_referral_reward", lambda *a, **k: {"status": "not_eligible"})
    assert not s.approve_payment_sync(payment_id, "synthetic").success
    assert sql("SELECT status FROM payments WHERE id=?", (payment_id,))[0][0] == "processing"
    with pytest.raises(RuntimeError, match="Повтор запрещён"):
        s.reset_payment_processing_sync(payment_id, "synthetic")
    with monkeypatch.context() as patch:
        patch.setattr(s, "get_client_record_sync", lambda _email: {
            "normalized": dict(panel, expiry_time=expected-1), "inbound_ids": [17],
        })
        with pytest.raises(RuntimeError, match="ожидаемый срок"):
            s.finalize_payment_processing_sync(payment_id, "synthetic")
    result = s.finalize_payment_processing_sync(payment_id, "synthetic")
    assert result.success and result.subscription.expiry_time == expected
    assert s.finalize_payment_processing_sync(payment_id, "synthetic").already_processed
    assert writes == [owner]


def test_legacy_processing_requires_evidence_or_manual_closure(app, sample, monkeypatch):
    ids, sql = sample
    s = app["subscriptions"]
    expected = 1900000000100
    mocked_panel = {
        "email": "synthetic", "uuid": "synthetic-uuid", "sub_id": "synthetic-sub",
        "expiry_time": expected, "enable": True,
    }
    monkeypatch.setattr(s, "get_client_record_sync", lambda _email: {"normalized": mocked_panel, "inbound_ids": []})
    monkeypatch.setattr(app["referral_rewards"], "apply_referral_reward", lambda *a, **k: {"status": "not_eligible"})

    sql("UPDATE users SET email='synthetic', uuid='synthetic-uuid' WHERE tg_id=?", (ids[0],))
    first, _ = app["payment_submission"].submit_receipt_sync(
        ids[0], "synthetic", "receipt", 200, "test-"+secrets.token_hex(16), "synthetic",
    )
    sql("UPDATE payments SET status='processing',last_error='synthetic lost response' WHERE id=?", (first,))
    with pytest.raises(RuntimeError, match="Укажите подтверждённый срок"):
        s.finalize_payment_processing_sync(first, "web")
    with pytest.raises(RuntimeError, match="ожидаемый срок"):
        s.finalize_payment_processing_sync(first, "web", verified_legacy_expiry=expected-1000)
    assert s.finalize_payment_processing_sync(first, "web", verified_legacy_expiry=expected).success

    second, _ = app["payment_submission"].submit_receipt_sync(
        ids[1], "synthetic", "receipt", 200, "test-"+secrets.token_hex(16), "synthetic",
    )
    sql("UPDATE payments SET status='processing',last_error='synthetic rejected' WHERE id=?", (second,))
    s.close_unapplied_payment_sync(second, "web")
    assert sql("SELECT status FROM payments WHERE id=?", (second,))[0][0] == "declined"

def test_distinct_family_receipts_and_retries(app, sample, monkeypatch):
    ids, sql = sample
    owner, member = ids[:2]
    billing = app['billing']
    billing.approve_profile_link_sync(billing.create_profile_link_request_sync(owner), member)
    submit = app['payment_submission']
    quotes = [submit.open_purchase_quote_sync(p, owner, 400, 30, 'test') for p in (owner, member)]
    def send(index):
        return submit.record_quoted_receipt_sync((owner, member)[index], quotes[index]['purchase_token'],
                                                 '', f'family-file-{index}', False, 'test', ocr_required=False)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(send, [0, 1]))
    assert all(created for _, created, _ in results)
    assert len({pid for pid, _, _ in results}) == 2
    assert sum(bool(reason) for _, _, reason in results) == 1
    second, _, reason = next(result for result in results if result[2])
    assert 'отдельный перевод' in reason
    assert not app['subscriptions'].approve_payment_sync(second, 'ocr:auto').success
    for i in range(2):
        assert send(i)[:2] == (results[i][0], False)
    fresh = submit.open_purchase_quote_sync(owner, owner, 400, 30, 'test')
    same_file = submit.record_quoted_receipt_sync(owner, fresh['purchase_token'], '', 'family-file-1', False, 'test')
    assert same_file[:2] == (results[1][0], False)
    assert len(sql('SELECT id FROM payments WHERE tg_id=?', (owner,))) == 2
    activated = []
    def extend(tg_id, username, days, db_path, *, before_write):
        activated.append((tg_id, days))
        return app['subscriptions'].SubscriptionResult(tg_id, username, 'demo', 'uuid', 'sub', 1900000000000, True)
    monkeypatch.setattr(app['subscriptions'], 'ensure_subscription_sync', extend)
    monkeypatch.setattr(app['referral_rewards'], 'apply_referral_reward', lambda *a, **k: {'status':'not_eligible'})
    for _ in range(2):
        app['subscriptions'].approve_payment_sync(second, 'web', accept_original_quote=True)
    assert activated == [(owner, 30)]


def test_payment_queue_keeps_old_open_cases_after_501_archive_entries(app, sample):
    users, _ = sample
    with app['db'].connect() as conn:
        old = conn.execute("INSERT INTO payments(tg_id,status) VALUES (?,NULL) RETURNING id", (users[0],)).fetchone()[0]
        conn.execute("INSERT INTO payments(tg_id,status) SELECT ?, 'approved' FROM generate_series(1,501)", (users[0],))
        read = app['billing'].list_payment_page
        assert old in [r['id'] for r in read(conn, history=False, page_number=1, page_size=50)]
        archive = []
        for page_number in range(1,12):
            rows = read(conn, history=True, page_number=page_number, page_size=50)
            archive.extend(r['id'] for r in rows[:50] if r['tg_id']==users[0])
        assert len(set(archive)) == len(archive) == 501
        assert archive == sorted(archive, reverse=True)

@pytest.fixture
def receipt_flow(app, sample, monkeypatch):
    """Use the real quote, review and claim paths, replacing only the remote grant."""
    ids, sql = sample
    s, submit, ocr = (app[k] for k in ("subscriptions", "payment_submission", "receipt_ocr"))
    grants = []

    def grant(tg_id, username, days, db_path, *, before_write):
        before_write("fixture", "uuid", 2000000000000, True, (1,))
        grants.append((tg_id, days))
        return s.SubscriptionResult(tg_id, username, "fixture", "uuid", "sub", 2000000000000, True)

    monkeypatch.setattr(s, "ensure_subscription_sync", grant)
    monkeypatch.setattr(app["referral_rewards"], "apply_referral_reward", lambda *a, **k: {"status": "not_eligible"})

    def record(index, file_id=None, required=None):
        uid = ids[index]
        quote = submit.open_purchase_quote_sync(uid, uid, 200, 30, "test")
        pid, created, reason = submit.record_quoted_receipt_sync(
            uid, quote["purchase_token"], "demo", file_id or secrets.token_hex(16),
            False, "test", ocr_required=required,
        )
        assert created and not reason
        return pid

    def analyze(pid):
        return ocr.analyze_payment_receipt("test", pid, b"same-demo-receipt", receiver="Test Person",
                                           phone="", minimum_amount=200, ocr_text="Получатель Test Person\nСумма перевода 200 ₽\nВыполнено")

    return s, record, analyze, grants, sql


def test_pending_ocr_blocks_admin_then_rejects_duplicate(receipt_flow):
    s, record, analyze, grants, sql = receipt_flow
    first, second = record(0), record(1)
    assert analyze(first).passed
    assert s.approve_payment_sync(first, "ocr:auto").success
    for actor in ("web", "telegram", "ocr:auto"):
        assert not s.approve_payment_sync(second, actor, accept_original_quote=True).success
    assert analyze(second).status == "duplicate"
    assert not s.approve_payment_sync(second, "web", accept_original_quote=True).success
    assert tuple(sql("SELECT status,ocr_status FROM payments WHERE id=?", (second,))[0]) == ("pending", "duplicate")
    assert len(grants) == 1


def test_stale_ocr_explicit_release_and_late_result(receipt_flow):
    s, record, analyze, grants, sql = receipt_flow
    pid = record(0)
    assert not s.release_stale_ocr_sync(pid, "test")
    sql("UPDATE payments SET created_at=CAST(CURRENT_TIMESTAMP - INTERVAL '15 minutes' AS TEXT) WHERE id=?", (pid,))
    assert not s.approve_payment_sync(pid, "web").success
    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(lambda _: s.release_stale_ocr_sync(pid, "test"), range(2))) == 1
    assert not s.approve_payment_sync(pid, "ocr:auto").success
    assert not analyze(pid).passed
    assert sql("SELECT ocr_status FROM payments WHERE id=?", (pid,))[0][0] == "error"
    assert s.approve_payment_sync(pid, "web").success
    assert not analyze(pid).passed
    assert len(grants) == 1


def test_same_file_without_ocr_cannot_grant_two_profiles(receipt_flow):
    s, record, analyze, grants, sql = receipt_flow
    same = secrets.token_hex(16)
    pids = [record(i, same, False) for i in range(2)]
    for pid in pids:
        status, note = sql("SELECT ocr_status,last_error FROM payments WHERE id=?", (pid,))[0]
        assert status == "manual" and "отключена" in note
        assert not s.approve_payment_sync(pid, "ocr:auto").success
    barrier = threading.Barrier(2)
    def approve(pid):
        barrier.wait(timeout=10)
        return s.approve_payment_sync(pid, "web").success
    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(approve, pids)) == 1
    assert len(grants) == 1


def test_decline_and_download_failure_do_not_override_completed_ocr(app, receipt_flow):
    import ast
    s, record, analyze, grants, sql = receipt_flow
    module = ast.parse((app["root"] / "main.py").read_text(encoding="utf8"))
    handler = next(node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == "mark_receipt_error")
    env = {"database_adapter": app["db"], "config": app["config"]}
    exec(compile(ast.Module(body=[handler], type_ignores=[]), "mark_receipt_error", "exec"), env)
    stale, declined = record(0), record(1)
    env["mark_receipt_error"](stale)
    assert not s.approve_payment_sync(stale, "ocr:auto").success
    assert s.approve_payment_sync(stale, "web").success
    assert not s.decline_payment_sync(declined, "web").get("already_processed")
    assert s.decline_payment_sync(declined, "web")["already_processed"]
    assert not analyze(declined).passed
    passed = record(2)
    assert analyze(passed).passed
    env["mark_receipt_error"](passed)
    assert sql("SELECT ocr_status FROM payments WHERE id=?", (passed,))[0][0] == "passed"
    assert len(grants) == 1

def test_declined_resubmission_never_reactivates_or_reveals_other_payer(app, sample, receipt_flow):
    s, record, analyze, grants, sql = receipt_flow
    ids, _ = sample
    submit = app["payment_submission"]
    file_id = secrets.token_hex(16)
    first = record(0, file_id)
    assert analyze(first).passed
    s.decline_payment_sync(first, "web")
    for payer in ids[:2]:
        quote = submit.open_purchase_quote_sync(payer, ids[0], 200, 30, "test")
        pid, created, note = submit.record_quoted_receipt_sync(payer, quote["purchase_token"], "", file_id, False, "test")
        assert not created and first == pid and "поддержк" in note
        assert ("отклонён" in note) == (payer == ids[0])
    second = record(2)
    assert analyze(second).status == "duplicate"
    for pid in (first, second):
        assert not s.approve_payment_sync(pid, "web", accept_original_quote=True).success
    assert not grants


@pytest.mark.parametrize("status", ["checking", "duplicate", "unknown"])
def test_unresolved_ocr_never_enters_approval_or_reconciliation(receipt_flow, status):
    s, record, analyze, grants, sql = receipt_flow
    pid = record(0)
    sql("UPDATE payments SET ocr_status=? WHERE id=?", (status, pid))
    assert not s.approve_payment_sync(pid, "web", accept_original_quote=True).success
    sql("UPDATE payments SET status='processing',last_error='manual review' WHERE id=?", (pid,))
    with pytest.raises(RuntimeError, match="Статус проверки"):
        s.finalize_payment_processing_sync(pid, "web")
    assert not grants
