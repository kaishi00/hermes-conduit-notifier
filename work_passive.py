"""Passive work delivery: no decisions from prose, no shared settings or timers."""
import hashlib
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

# Read as this code loads, so the receipt names the version that runs, not the files beside it.
try:
    VERSION = int(re.search(r'(?m)^version:.*\.(\d+)$', Path(__file__).with_name('plugin.yaml').read_text(encoding='utf-8'))[1])
except (OSError, TypeError, ValueError):
    VERSION = 0


# Whether a bot runs the new way of working when neither it nor its host chose: no, so a plugin update alone
# changes nothing for anyone. Conduit 2.8.0 and later, which draws it, turns it on for its host (work_store.host_managed_work).
DEFAULT = False
PARTS = True  # the parts that stand on it, unless one is turned off for support
MAIN = 'passive-v1'  # the part the others stand on, so the one the choice is kept for


def picked(home):
    """The bot's own choice from Edit Bot > Work: ``on``, ``off``, or None when it has none."""
    root = Path(home).resolve(strict=True)
    return _said(root, MAIN)


def _said(root, name):
    """What ``conduit/<name>`` says: ``on``, ``off`` or None. A file that isn't ours to trust is off."""
    flag = root / 'conduit' / name
    if not os.path.lexists(flag):
        return None
    try:
        if flag.is_symlink() or not flag.is_file() or flag.resolve().parent != root / 'conduit' or flag.stat().st_size >= 4096:
            return 'off'
        said = flag.read_text(encoding='utf-8').strip()
    except (OSError, ValueError):  # unreadable, or not text
        return 'off'
    # A trial left the bot's own folder in it. Another bot's came along with a copied folder, and chose nothing here.
    return 'on' if said in ('on', str(root)) else 'off' if said == 'off' else None


def pick(home, value):
    """Keeps the bot's own choice, whole, so a reader never sees half of it."""
    if value not in ('on', 'off'):
        raise ValueError('managed_work is on or off')
    folder = Path(home).resolve(strict=True) / 'conduit'
    folder.mkdir(exist_ok=True)
    spare = folder / f'.{MAIN}.{os.getpid()}.{time.monotonic_ns()}'
    try:
        spare.write_text(value + '\n', encoding='utf-8')
        os.replace(spare, folder / MAIN)
    finally:
        spare.unlink(missing_ok=True)


_answers = threading.local()


@contextmanager
def remembering():
    """Reads each switch once for all this thread asks in here: a list asks for them again on every row, and each
    answer takes several looks at the disk."""
    if getattr(_answers, 'kept', None) is not None:
        yield
        return
    _answers.kept = {}
    try:
        yield
    finally:
        _answers.kept = None


def switched(home, name):
    """Whether one part of it is on for this bot: its own choice, else its host's, else DEFAULT. The other parts
    are on unless ``conduit/<name>`` holds ``off``, for support."""
    kept = getattr(_answers, 'kept', None)
    if kept is None:
        return _switched(home, name)
    key = (str(home), name)
    if key not in kept:
        kept[key] = _switched(home, name)
    return kept[key]


def _switched(home, name):
    try:
        root = Path(home).resolve(strict=True)
        said = _said(root, name)
        if said is not None:
            return said == 'on'
        if name != MAIN:
            return PARTS
        from . import work_store
        host = work_store.host_managed_work(root)
        return DEFAULT if host is None else host == 'on'
    except (ValueError, OSError, RuntimeError, TypeError):
        return False


def enabled(home):
    return switched(home, MAIN)


def loaded(home):
    # Per-process receipt for the operator, not an authorization input.
    if not enabled(home):
        return
    try:
        import time
        from . import work_store, work_runtime
        if not work_store.exists(home):  # never makes a registry for a bot that has had no work
            return
        work_store.Store(home).set_meta('passive_loaded:' + str(os.getpid()), json.dumps({
            'at': time.time(), 'path': str(Path(__file__).resolve()), 'version': VERSION, 'runtime': work_runtime.enabled(home)}))
    except Exception:
        pass


def repeated_steps(store, work, progress):
    """A retry must not make an unchanged checklist look like new activity on the board."""
    if work.progress != progress or progress.get('ready') or progress.get('screen') or not enabled(store.home):
        return False
    try:
        import time
        with store._db() as con:
            row = con.execute("SELECT * FROM work WHERE ref=? AND session_id=? AND status='running' "
                              "AND closed_at=0 AND turn_at=? AND updated_at=?",
                              (work.ref, work.session_id, work.turn_at, work.updated_at)).fetchone()
            if not row or json.loads(row['progress']) != progress:
                return False
            stamp = hashlib.sha256(json.dumps([work.ref, work.session_id, work.created_at, work.turn_at,
                                               work.updated_at, progress], sort_keys=True).encode()).hexdigest()
            con.execute("INSERT OR IGNORE INTO events(ref,kind,who,source,at,key) "
                        "VALUES (?,'status_repeat','plugin',?,?,?)",
                        (work.ref, 'session:' + work.session_id, time.time(), 'repeat:' + stamp))
            return True
    except Exception:
        return False


class Kind(Enum):
    PROGRESS = 'progress'
    SIGNAL = 'signal'
    WAIT = 'process_wait'
    ANSWER = 'answer'
    FINAL = 'final'
    UPDATE = 'update'
    CONTEXT = 'context'


@dataclass(frozen=True)
class Event:
    kind: Kind
    work: object = None
    chat: str = ''
    item: str = ''
    text: str = ''
    payload: object = None


def _record(store, event, route, identity):
    ref = event.work.ref if event.work else ''
    stamp = hashlib.sha256(json.dumps([event.kind.value, route, identity], sort_keys=True).encode()).hexdigest()
    store.event_add(ref, 'dispatch', 'plugin', route, source=event.kind.value, key='dispatch:' + stamp)


def dispatch(store, event):
    """Return a typed routing decision. None always means ordinary coordination.
    Transport and history keys, not strings from the model, establish identity.
    """
    if not enabled(store.home):
        return None
    from . import work_tool, work_coord, work_replay
    e, w = event, event.work
    try:
        if e.kind is Kind.PROGRESS:
            if repeated_steps(store, w, e.payload):
                return 'unchanged'
            _record(store,e,'activity',[w.ref,w.session_id,w.turn_at,w.progress,e.payload])
        elif e.kind is Kind.SIGNAL:
            # Novel reports can expose unregistered dependencies; never filter them.
            _record(store,e,'judgment',[w.ref,w.session_id,w.turn_at,e.payload])
            return 'judgment'
        elif e.kind is Kind.WAIT:
            store.event_add(w.ref, 'process_wait', 'plugin', e.text, source='session:' + w.session_id,
                            key='process-wait:' + work_replay.fingerprint(w.ref,w.session_id,e.payload,e.text))
            return 'held'
        elif e.kind is Kind.ANSWER:
            return answer_route(store, e)
        elif e.kind is Kind.FINAL:
            # All ordinary final reports go to judgment, even a success-sounding one.
            # Hash the entire revision for retry dedup, never the clipped ledger line.
            if e.payload and e.payload == w.turn_at and w.session_id and work_tool._watched(w) and not work_tool._call_of(w):
                return 'turn-end:' + work_replay.fingerprint(w.ref,w.created_at,w.session_id,e.payload,e.text)
        elif e.kind is Kind.CONTEXT:
            if e.payload:
                # A replayed report is not permission to elide its dependents.
                keep = set(e.payload)
                with store._db(write=False) as con:
                    for row in con.execute("SELECT reply_to FROM work WHERE kind='ask_out' AND closed_at=0 AND status='waiting'"):
                        target=json.loads(row[0])
                        if target.get('to')=='work':
                            keep.add(target['ref'])
                    for row in con.execute("SELECT ref,also FROM proposals WHERE status='open'"):
                        keep.update([row[0], *row[1].split()])
                return keep
        elif e.kind is Kind.UPDATE:
            if not e.chat or work_tool._bot_chat_of(store.home) != e.chat:
                return None
            if e.item.startswith('queued-out-'):
                if work_coord.owner_receipt(store.home, store, e.item[7:], e.chat, e.text, retire=True):
                    return 'received'
    except Exception:
        import logging
        logging.getLogger(__name__).debug('Unproven work event; coordinator retains it', exc_info=True)
    return None


def reviews_clear(store, con, chat, work):
    """No review the user still has open is about this work, or asked in its chat."""
    from . import review_store, room_identity
    root = review_store.KeptReviews(room_identity.root_home(store.home)).directory
    if root.is_symlink():
        return False
    try:
        folders = list(root.iterdir())
    except FileNotFoundError:
        return True
    for folder in folders:
        if not folder.name.startswith('rv-'):
            continue
        path = folder / review_store.META
        if folder.is_symlink() or path.is_symlink() or not review_store.REVIEW_ID.fullmatch(folder.name):
            return False
        meta = json.loads(path.read_text())
        if not review_store._well_formed(meta):
            return False
        if meta.get('done') is True and meta['rounds'] and review_store._settled_round(meta['rounds'][-1]):
            continue
        if work.ref == meta['for'] or work.session_id in meta['sessions']:
            return False
        if chat in meta['sessions'] and not con.execute("SELECT 1 FROM work WHERE ref=? AND coordinator=? AND kind='workstream' "
                "AND created_at<=? AND session_id!=''", (meta['for'], chat, meta['at'])).fetchone():
            return False
    return True


def bind_answer(store, ask, worker):
    """The coordinator's explicit work_ask(for=) is a single directed edge, not authority to execute an answer."""
    if not worker or not enabled(store.home):
        return
    try:
        store.event_add(worker.ref, 'dependency_bound', 'plugin', ask.ref, source=ask.ask_id,
                        key='edge:'+ask.ask_id, detail=edge(ask,worker))
    except Exception:
        pass


def edge(ask,w):
    from . import work_worker_ask
    return hashlib.sha256(json.dumps([ask.ask_id,ask.ref,ask.created_at,ask.reply_to,ask.requested_by,
        ask.executor.get('bot'),ask.coordinator,w.ref,w.session_id,w.created_at,w.reopened_at,w.reply_to,
        work_worker_ask.owner(w),w.coordinator],sort_keys=True).encode()).hexdigest()


def answer_route(store,e):
    from . import work_tool, work_worker_ask
    ask, w = e.work, e.payload
    if not w or not w.session_id or w.closed_at or w.left_alone_at or w.status in ('stopped','interrupted','failed','ready'):
        return 'judgment'
    if (not e.chat or w.coordinator!=e.chat or ask.coordinator!=e.chat or ask.closed_at or ask.status!='done'
            or ask.reply_to != {'to':'work','ref':w.ref} or not work_tool._watched(w) or work_tool._call_of(w)):
        return 'judgment'
    original=store.event_by_key('edge:'+ask.ask_id)
    if not original or original['detail'] != edge(ask,w):
        return 'judgment'
    from . import work_runtime
    # Left for its bot to judge, not stopped: what it asked for itself still goes to it, if it can have a slot.
    left=(w.status=='waiting' and ask.requested_by=={'by':'worker','work':w.ref} and work_runtime.enabled(store.home)
          and work_runtime.state(store,w.ref)=='blocked')
    if w.status in work_tool._RUNNING_STATES or left:
        _record(store,e,'worker_answer',[ask.ask_id,w.ref,w.session_id,ask.updated_at])
        return 'deliver'
    # Starting a new turn, unlike adding data to an active one, requires
    # the original edge and unchanged recipient. A receipt is not permission.
    if (w.status != 'done' or not e.chat or ask.coordinator != e.chat or w.coordinator != e.chat
            or ask.status!='done' or ask.closed_at or ask.reply_to != {'to':'work','ref':w.ref}
            or ask.requested_by not in ({'by':by,'work':w.ref} for by in ('worker','coordinator'))
            or work_worker_ask.owner(w) != {'by':'user','via':e.chat} or w.reply_to != {'to':'coordinator','session':e.chat}):
        return 'judgment'
    from . import work_store
    with store._db() as con:
        if not reviews_clear(store,con,e.chat,w):
            return 'judgment'
        row = con.execute("SELECT detail FROM events WHERE key=? AND kind='dependency_bound' AND ref=?",
                          ('edge:'+ask.ask_id,w.ref)).fetchone()
        if (not row or row[0] != edge(ask,w) or not work_tool._watched(w) or work_tool._call_of(w)
                or w.error or w.repo or w.progress.get('ready') or w.progress.get('screen')
                or store.coordination() != 'auto' or not clear_edges(con,w,ask)  # Ask Me First: starting idle work on an answer is the coordinator's call
                or not con.execute("SELECT 1 FROM work WHERE ref=? AND status='done' AND updated_at=? "
                                   "AND session_id=? AND closed_at=0 AND left_alone_at=0",
                                   (w.ref,w.updated_at,w.session_id)).fetchone()):
            return 'judgment'
        # Reserve the idle slot and claim this edge in the same transaction.
        # A crash cannot authorize a second resume. A declined/revised edge
        # goes to the coordinator with the original answer instead.
        current=work_store._work(con.execute('SELECT * FROM work WHERE ref=?',(w.ref,)).fetchone())
        current_ask=work_store._work(con.execute('SELECT * FROM work WHERE ref=?',(ask.ref,)).fetchone())
        if (current != w or current_ask != ask or not enabled(store.home)
                or con.execute(f'SELECT COUNT(*) FROM work WHERE {work_store._RUNNING}').fetchone()[0] >= store.max_running()):
            return 'judgment'
        if not con.execute("INSERT OR IGNORE INTO events(ref,kind,who,source,at,key) "
                           "VALUES (?,'dependency_ready','plugin',?,?,?)",
                           (w.ref,ask.ask_id,time.time(),'ready:'+ask.ask_id)).rowcount:
            return 'judgment'
        con.execute("UPDATE work SET status='running',updated_at=? WHERE ref=?", (time.time(),w.ref))
    return 'resume'


def clear_edges(con,w,ask):
    if (con.execute("SELECT 1 FROM proposals WHERE status='open'").fetchone()
            or con.execute("SELECT 1 FROM events WHERE ref IN (?,?) AND kind IN "
                           "('flag','assumes','user','failed','changed','found','sent') AND at>=?",
                           (w.ref,ask.ref,ask.created_at)).fetchone()
            or con.execute("SELECT 1 FROM requests WHERE done_at=0").fetchone()):
        return False
    for row in con.execute("SELECT reply_to FROM work WHERE kind='ask_out' AND status='waiting' AND closed_at=0"):
        target=json.loads(row[0])
        if target.get('to') != 'work' or not target.get('ref') or target['ref']==w.ref:
            return False
    return True
