"""The steps of an execute_code cell, each with an ID of its own.

The code kernel copies the cell's context but gives the tool calls inside it no
call IDs, so two of the same tool at once couldn't be told apart. One is minted
where each is actually dispatched. A tool is never invoked a second time here,
and no arguments or outputs are kept.
"""
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import threading
import time
import uuid

from . import work_runtime as rt, work_store


_PREFIX=rt.CELL


@dataclass
class Cell:
    store: object
    ref: str
    generation: str
    began: float
    sid: str
    task: str
    turn: str
    lock: object=field(default_factory=threading.Lock)
    sealed: bool=False

    def current(self,con):
        a=rt.get(con,self.ref)
        return bool(a and a['id']==self.generation and a['state']=='working' and a['session']==self.sid
                    and a['turn']==self.began and rt.current(con,a))


_parent: ContextVar[Cell | None] = ContextVar('conduit_owner_cell', default=None)


def inner(sid,call):
    cell=_parent.get()
    return bool(cell and not call and sid==cell.sid)


def outcome(result):
    """How a call inside the cell ended, from its own answer: ok, error, or unknown when it says neither."""
    try:data=json.loads(result) if isinstance(result,str) else result
    except ValueError:return 'unknown'
    if not isinstance(data,dict):return 'unknown'
    if data.get('timed_out') or data.get('cancelled') or data.get('blocked') or data.get('status') in ('denied','blocked','cancelled','timed_out'):
        return 'unknown'
    return 'error' if data.get('error') or data.get('success') is False or data.get('ok') is False or data.get('exit_code') else 'ok'


def _begin(cell,call,name):
    """The step's row, or None once the cell or the turn it ran in is over."""
    with cell.lock,cell.store._db() as con:
        if cell.sealed or not cell.current(con):return None
        return con.execute('''INSERT INTO steps(ref,session_id,turn_id,tool_call_id,tool,summary,started_at)
            VALUES (?,?,?,?,?,?,?)''',(cell.ref,cell.sid,cell.turn,call,name,'execute_code child',time.time())).lastrowid


def _child(cell,kwargs,invoke):
    name=kwargs['tool_name']
    if (kwargs.get('task_id'),kwargs.get('session_id'),kwargs.get('turn_id'))!=(cell.task,cell.sid,cell.turn):
        return invoke()
    call=_PREFIX+uuid.uuid4().hex
    try:step=_begin(cell,call,name)
    except Exception:
        rt.log_route(cell.store,'cell-child-unrecorded',work=cell.ref)
        step=0  # keeping a record never stops the work, and a job it starts is still one to wait for
    if step is None:return invoke()
    # An exception or a lost callback leaves the row open. Never dispatched again.
    result=invoke()
    closed=False
    if step:
        try:
            with cell.lock,cell.store._db() as con:
                if not cell.sealed and cell.current(con):
                    closed=con.execute('UPDATE steps SET ended_at=?,outcome=? WHERE id=? AND ended_at=0',(time.time(),outcome(result),step)).rowcount==1
        except Exception:
            rt.log_route(cell.store,'cell-child-unknown',work=cell.ref)
    if closed:  # one that ends after its cell or its turn says nothing about the turn that's on now
        try:
            from . import work_decisions
            work_decisions.observed(cell.store.home,cell.store.get(cell.ref),name,call,outcome(result)=='ok',result)
        except Exception:
            rt.log_route(cell.store,'cell-evidence-unrecorded',work=cell.ref)
    if name=='terminal' and outcome(result)=='ok':
        try:  # a job started inside a cell is one the work can wait for, as any other
            from . import work_tool as t
            t._process_receipt(cell.store.home,cell.store.get(cell.ref),cell.sid,result,call)
        except Exception:
            rt.log_route(cell.store,'cell-launch-unrecorded',work=cell.ref)
    return result


def _cell(sid,task,turn):
    """The running assignment this cell works for, or None."""
    from . import work_tool as t
    home,w=t._workstream(sid)
    if not w or not home or t._is_child(sid):return None
    store=work_store.Store(home)
    with store._db(write=False) as con:a=rt.get(con,w.ref)
    if not a or a['state']!='working' or a['session']!=sid or a['turn']!=w.turn_at:return None
    return Cell(store,w.ref,a['id'],w.turn_at,sid,task,turn)


def observe(kwargs,invoke):
    from . import work_tool as t
    parent=_parent.get()
    if parent is not None and not kwargs.get('tool_call_id'):
        return _child(parent,kwargs,invoke)
    if kwargs.get('tool_name')!='execute_code':return invoke()
    sid=kwargs.get('session_id');task=kwargs.get('task_id');turn=kwargs.get('turn_id');call=kwargs.get('tool_call_id')
    if not all(isinstance(v,str) and v for v in (sid,task,turn,call)) or not rt.enabled(t._home()):return invoke()
    try:cell=_cell(sid,task,turn)
    except Exception:
        rt.log.warning('assignment: a cell runs without step records',exc_info=True)
        cell=None
    if cell is None:return invoke()
    mark=_parent.set(cell)
    try:return invoke()
    finally:
        _parent.reset(mark)
        with cell.lock:cell.sealed=True


def interrupted(store,w):
    # A missing result must not let the legacy restart path re-run a cell.
    if w.status!='interrupted' or not rt.enabled(store.home):return False
    with store._db() as con:
        a=rt.get(con,w.ref)
        if not a or not rt.current(con,a) or a['state'] not in ('working','waiting','recovering'):return False
        # Only its last turn can have been cut off in a cell; what an earlier one left unwritten was over with that turn.
        if not con.execute("SELECT 1 FROM steps WHERE ref=? AND ended_at=0 AND started_at>=? AND (tool='execute_code' OR tool_call_id LIKE 'cell-child:%')",(w.ref,w.turn_at)).fetchone():return False
        rt.save(con,a,'blocked','cell-result-missing')
        return True
