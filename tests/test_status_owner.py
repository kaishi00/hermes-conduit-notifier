from test_assignment_runtime import runtime,on,home,hermes,bots,work,rt,assign,launch,snapshot,end,call,WORKER,BOT_CHAT


def test_unfinished_not_decision(runtime,on,home,hermes,monkeypatch):
    assign(on,hermes)
    monkeypatch.setattr(work.work_broker.Broker,'wake',lambda *_:'queued')
    end(runtime,'Missing proof',None)
    w=on.get('W1')
    assert snapshot(on)['state']=='blocked' and not w.closed_at and not work.waits_on_user(w),w.status
    assert not on.resolved() and not runtime.messages[BOT_CHAT]
    assert work._close(home,on,{'ref':'W1'})['ok']
    assert snapshot(on)['state']=='resolved' and not snapshot(on).get('item')


def test_pending_then_real_decision(runtime,on,home,hermes,monkeypatch):
    assign(on,hermes)
    launch(runtime,'proc_b4922cd25971',61)
    end(runtime,'[SILENT]',None)
    assert snapshot(on)['state']=='waiting' and not work.waits_on_user(on.get('W1'))
    work.turn_started(WORKER)
    work.needs_you(WORKER,'Approval required')
    assert work.waits_on_user(on.get('W1'))=='needs_you'
