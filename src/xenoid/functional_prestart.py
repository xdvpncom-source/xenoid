"""Declared optional component hook at the original post-graphics start boundary.

This proposal supplies no default descriptor and cannot enable itself. Its
checked package adapter must own the SDK/QA lifecycle lease and private-mount
child, or refuse before component writes. The original caller retains NativeEX.
"""
from __future__ import annotations
import hashlib,importlib.util,json,os,re,stat,sys
from pathlib import Path
DESCRIPTOR=Path('/opt/xenoid-fleet/input-addon/prestart.json')
SCHEMA='dev.xenoid.functional-prestart/v1'

def need(value,code):
 if not value:raise RuntimeError('functional_prestart_'+code)
def identity(s):return(s.st_dev,s.st_ino,s.st_mode,s.st_uid,s.st_gid,s.st_nlink,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
def read(path,maximum=1024*1024):
 path=Path(path);need(path.is_absolute(),'absolute_path')
 for parent in reversed(path.parents):
  st=parent.lstat();need(stat.S_ISDIR(st.st_mode)and st.st_uid==0 and not st.st_mode&0o022,'parent_trust')
 before=path.lstat();fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC)
 with os.fdopen(fd,'rb')as f:
  opened=os.fstat(f.fileno());raw=f.read(maximum+1);after=os.fstat(f.fileno())
 need(stat.S_ISREG(before.st_mode)and before.st_uid==0 and before.st_nlink==1 and not before.st_mode&0o022
      and identity(before)==identity(opened)==identity(after)==identity(path.lstat())
      and len(raw)==before.st_size<=maximum,'file_trust_or_change')
 return raw

def before_start(manager,container_id):
 """Called only after original G resume/apply/verify, before the real start."""
 if not os.path.lexists(DESCRIPTOR):return {'ok':True,'selected':False}
 from .operation_lock import operation_lock_is_held
 need(os.geteuid()==0 and operation_lock_is_held(manager.context.instance_id),'original_native_lock_required')
 raw=read(DESCRIPTOR);declaration=json.loads(raw)
 need(declaration.get('schema')==SCHEMA and declaration.get('projectRoot')==str(manager.context.project_root)
      and declaration.get('graphicsDriverUpgradePermitted')is False
      and declaration.get('identityOrSdkControlsPermitted')is False,'declaration_scope')
 scope=declaration.get('scope',{'mode':'registered'})
 need(type(scope)is dict and scope.get('mode')in('registered','frozen-canary'),'scope')
 if scope['mode']=='frozen-canary':
  ids=scope.get('instanceIds');need(type(ids)is list and ids and len(ids)==len(set(ids))and all(type(i)is str and re.fullmatch('[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}',i)is not None for i in ids),'canary_scope')
  if manager.context.instance_id not in ids:return {'ok':True,'selected':False,'outsideDeclaredCanaryScope':True}
 ref=declaration.get('adapterRef');need(type(ref)is dict and set(ref)=={'path','sha256','bytes'}
      and ref['path']==str(DESCRIPTOR.parent/'prestart_adapter.py')
      and re.fullmatch('[a-f0-9]{64}',str(ref['sha256']))is not None,'adapter_reference')
 source=read(ref['path']);need(len(source)==ref['bytes']and hashlib.sha256(source).hexdigest()==ref['sha256'],'adapter_pin')
 manager.ensure_instance_lease();before,error=manager._owned_container_record()
 need(before is not None and before.get('Id')==container_id
      and(before.get('State')or{}).get('Running')is False,'stopped_selected_container_required')
 name='xenoid._declared_prestart_'+hashlib.sha256(raw).hexdigest();spec=importlib.util.spec_from_loader(name,loader=None)
 module=importlib.util.module_from_spec(spec);module.__file__=ref['path'];sys.modules[name]=module
 try:
  exec(compile(source,ref['path'],'exec'),module.__dict__)
  result=module.prestart_apply(manager,container_id,declaration)
 finally:sys.modules.pop(name,None)
 need(read(DESCRIPTOR)==raw and read(ref['path'])==source,'package_changed')
 after,error=manager._owned_container_record()
 need(after is not None and after.get('Id')==container_id
      and(after.get('State')or{}).get('Running')is False,'container_changed_or_started')
 if type(result)is dict and result.get('optionalComponentExplicitlyUndone')is True:
  need(result.get('ok')is True and result.get('pendingExternalMaintenance')is False
       and result.get('originalGraphicsVerifiedUnchanged')is True and result.get('rootfsInodePreserved')is True,'undo_not_verified')
  return {'ok':True,'selected':False,'explicitlyUndone':True,'components':result}
 need(type(result)is dict and result.get('ok')is True
      and result.get('inputState')in('APPLIED','OWNED_BY_GRAPHICS_VERIFIED')
      and result.get('metadataState')in('APPLIED','PRESENT_VERIFIED')
      and result.get('pendingExternalMaintenance')is False
      and result.get('originalGraphicsVerifiedUnchanged')is True
      and result.get('rootfsInodePreserved')is True,'component_not_ready')
 return {'ok':True,'selected':True,'components':result,'declarationSha256':hashlib.sha256(raw).hexdigest()}

def refuse_graphics_rollback(state_path):
 """Refuse external component dependencies before original rollback markers.

 Component undo is intentionally separate. Even retained UNDONE history is not
 erased or inferred to authorize a whole-image rollback. With no external
 history, the original receipt/journal validators and typed upgrade undo own
 every legacy22/25/27 or versioned graphics decision unchanged.
 """
 state=Path(state_path);iid=state.parent.name
 for family in('input-addon-state','functional-prestart'):
  need(not os.path.lexists(Path('/var/lib/xenoid-fleet')/family/iid),'external_component_requires_dedicated_undo')
