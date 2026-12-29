"""Work presentation and authority are separate. None of these paths grant a gate."""
from dataclasses import replace
import time
from . import work_runtime as rt, work_store

#: As many finished ones as the apps fill a bot's bar and its sidebar rows with.
LAST=3


def listed(store):
    """The last finished, put away as their results landed. The user's own list keeps them, as if open, until three newer
    ones finish: it's where the apps look for a bot's last work (Eric, 2026-12-23). The coordinator goes by the row."""
    if not rt.enabled(store.home) or not store.path.is_file():return []
    kept=[]
    with store._db(write=False) as con:
        for row in con.execute("SELECT * FROM work WHERE kind='workstream' AND status='done' AND resolved_by='bot' AND closed_at>0 ORDER BY closed_at DESC"):
            w=work_store._work(row);a=rt.get(con,w.ref)
            # Closed again since, it's put away for good.
            if (not a or a['state']!='completed' or not a.get('resolved_item') or not w.session_id
                    or a.get('put_away',w.closed_at)!=w.closed_at):continue
            kept.append(replace(w,closed_at=0.0,resolved_by=''))
            if len(kept)==LAST:break
    return kept


def shown(store,w):
    """The row as the user's list has it."""
    return next((x for x in listed(store) if x.ref==w.ref),w) if w.closed_at else w


def pending(store,w):
    """Reconciliation belongs to the coordinator, not the owner. Never hide a real stop."""
    if w.status!='running' or w.error or w.closed_at or w.progress.get('screen') or w.progress.get('ready'):return False
    with store._db(write=False) as con:
        a=rt.get(con,w.ref)
        return bool(a and a['state']=='blocked' and rt.current(con,a) and a['turn']==w.turn_at)


def report_key(w):
    """Identify a saved report without matching words supplied by the worker. Pinning can change updated_at, and
    condensing its chat session_id."""
    return 'report-'+rt.token(w.ref,w.created_at,w.reopened_at,w.coordinator,w.turn_at,w.last_result)+'-'


def kept_report_key(store, before, settled):
    """A quiet completion notice can update delivery status, never grant a retry."""
    with store._db(write=False) as con:
        a = rt.get(con, settled.ref)
        if not (a and a.get('previous_report_turn') and a['state'] == 'blocked'
                and rt.current(con, a) == settled and before.turn_at == settled.turn_at):
            return ''
        previous = replace(before, turn_at=a['previous_report_turn'])
        _, last = report_delivery(con, previous, hint=True)
        return report_key(settled) if last and last['outcome'] in ('refused', 'permission_denied') else ''


def delivery_unconfirmed(store,w):
    # A busy Bot Chat leaves the line pending. A terminal 'refused' can also mean a submit timed out, and one
    # Hermes was stopped too long to send 'expired': say only that delivery wasn't confirmed. Never replay on
    # the strength of this presentation hint.
    with store._db(write=False) as con:
        _, last = report_delivery(con, w, hint=True)
        return bool(last and last['outcome'] in _UNCONFIRMED)


_UNCONFIRMED = ('refused', 'expired', 'unknown', 'permission_denied', 'owner_busy', 'not_sent')


def report_delivery(con, w, *, hint=False):
    """One exact report and its last owner attempt. A later failed notice keeps
    the presentation hint, but ANY later notice retires the owner action."""
    rows = con.execute("SELECT rowid,id,outcome,created_at FROM outbox WHERE id GLOB ? AND ref=? "
                       "AND kind='line' AND target=? LIMIT 2", (report_key(w)+'*', w.ref, w.coordinator)).fetchall()
    if len(rows) != 1:
        return None, None
    line = rows[0]
    later = con.execute("SELECT outcome FROM outbox WHERE ref=? AND kind='line' AND target=? "
                        "AND (created_at>? OR rowid>?)", (w.ref, w.coordinator, line['created_at'], line['rowid']))
    if any(not hint or row['outcome'] not in _UNCONFIRMED for row in later):
        return None, None
    if line['outcome'] != 'permission_denied':
        return line, line
    attempt = con.execute("SELECT id,outcome FROM outbox WHERE id GLOB ? AND ref=? AND kind='wake' AND target=? "
                          "ORDER BY rowid DESC LIMIT 1", (line['id']+'-*', w.ref, w.coordinator)).fetchone()
    return line, attempt or line


def close(store,w):
    """An explicit administrative close fences a blocked assignment; it isn't a successful result."""
    with store._db() as con:
        a=rt.get(con,w.ref)
        if not a or a['state'] not in ('blocked','needs_input'):return None
        owner=rt.current(con,a)
        if (not owner or owner!=w or owner.closed_at or owner.pinned_at or owner.status not in ('waiting','interrupted','failed','done','ready')):return False
        now=time.time()
        con.execute("UPDATE work SET closed_at=?,updated_at=?,resolved_by='bot' WHERE ref=?",(now,now,w.ref))
        a['intent']=''
        rt.save(con,a,'resolved','manual-resolution-not-proof')
        return True
