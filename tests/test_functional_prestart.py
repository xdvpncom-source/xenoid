"""Portable optional-hook tests; no daemon, component or lifecycle calls.

Present-descriptor tests use an explicit read/UID fixture endpoint. The original
Native operation ContextVar and real file lock execute on owned temporary files.
"""
import json,tempfile,types,unittest
from pathlib import Path
from unittest.mock import patch
from xenoid import functional_prestart as F
from xenoid.operation_lock import instance_operation_lock

IID='11111111-2222-4333-8444-555555555555'
OTHER='aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
class Tests(unittest.TestCase):
 def setUp(self):
  t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name).resolve();self.descriptor=self.root/'package/prestart.json';self.descriptor.parent.mkdir();self.state=self.root/'instances'/IID
  self.manager=types.SimpleNamespace(context=types.SimpleNamespace(instance_id=IID,project_root=self.root/'project'))
 def declaration(self):
  return {'schema':F.SCHEMA,'projectRoot':str(self.manager.context.project_root),'graphicsDriverUpgradePermitted':False,'identityOrSdkControlsPermitted':False}
 def present(self,value):
  self.descriptor.write_text(json.dumps(value));return patch.multiple(F,DESCRIPTOR=self.descriptor,read=lambda p,**kw:Path(p).read_bytes())
 def test_absent_descriptor_is_inert_before_manager_or_lock_access(self):
  with patch.object(F,'DESCRIPTOR',self.descriptor):self.assertEqual(F.before_start(object(),'synthetic-container'),{'ok':True,'selected':False})
 def test_present_descriptor_requires_original_native_context(self):
  self.descriptor.write_text('{}')
  with patch.object(F,'DESCRIPTOR',self.descriptor),patch.object(F.os,'geteuid',return_value=0):
   with self.assertRaisesRegex(RuntimeError,'original_native_lock_required'):F.before_start(self.manager,'synthetic-container')
 def test_outside_declared_canary_does_not_load_adapter_or_access_container(self):
  value=self.declaration();value['scope']={'mode':'frozen-canary','instanceIds':[OTHER]}
  with self.present(value),patch.object(F.os,'geteuid',return_value=0),instance_operation_lock(self.state,timeout_seconds=0):
   self.assertEqual(F.before_start(self.manager,'synthetic-container'),{'ok':True,'selected':False,'outsideDeclaredCanaryScope':True})
 def test_wrong_adapter_hash_refuses_before_execution_or_container_access(self):
  adapter=self.descriptor.parent/'prestart_adapter.py';adapter.write_text('raise AssertionError("must not execute")\n');value=self.declaration();value['adapterRef']={'path':str(adapter),'sha256':'0'*64,'bytes':adapter.stat().st_size}
  with self.present(value),patch.object(F.os,'geteuid',return_value=0),instance_operation_lock(self.state,timeout_seconds=0):
   with self.assertRaisesRegex(RuntimeError,'adapter_pin'):F.before_start(self.manager,'synthetic-container')
 def test_only_external_history_for_this_instance_refuses_graphics_rollback(self):
  fleet=self.root/'fleet';fleet.mkdir();original_path=Path
  def mapped(value):return fleet if str(value)=='/var/lib/xenoid-fleet'else original_path(value)
  state=self.state/'graphics-patch'
  with patch.object(F,'Path',mapped):
   F.refuse_graphics_rollback(state)
   (fleet/'functional-prestart'/OTHER).mkdir(parents=True);F.refuse_graphics_rollback(state)
   for family in('functional-prestart','input-addon-state'):
    history=fleet/family/IID;history.mkdir(parents=True);(history/'retained-history.json').write_text('{"state":"UNDONE"}\n')
    with self.assertRaisesRegex(RuntimeError,'external_component_requires_dedicated_undo'):F.refuse_graphics_rollback(state)
    (history/'retained-history.json').unlink();history.rmdir()
if __name__=='__main__':unittest.main()
