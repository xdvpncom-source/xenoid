"""Real flock/export/ContextVar tests on owned TempFS and child processes."""
import contextvars,os,selectors,subprocess,sys,tempfile,time,unittest
from pathlib import Path
from xenoid import operation_lock as O
from xenoid.config import InstanceError

IID='11111111-2222-4333-8444-555555555555'
class Tests(unittest.TestCase):
 def setUp(self):
  t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.state=Path(t.name).resolve()/IID
 def probe(self):
  script='import fcntl,os,sys\nf=os.open(sys.argv[1],os.O_RDWR)\ntry:fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)\nexcept BlockingIOError:sys.exit(2)\nfinally:os.close(f)\n'
  return subprocess.run([sys.executable,'-B','-c',script,str(self.state/'operation.lock')],capture_output=True,timeout=5).returncode
 def test_original_context_reentrancy_export_and_normal_release(self):
  with self.assertRaises(InstanceError):O.export_operation_lock(IID)
  with O.instance_operation_lock(self.state,timeout_seconds=0):
   self.assertTrue(O.operation_lock_is_held(IID));self.assertEqual(self.probe(),2)
   with O.instance_operation_lock(self.state,timeout_seconds=0):
    fd,identity=O.export_operation_lock(IID)
    try:self.assertEqual(identity['path'],str(self.state/'operation.lock'));self.assertEqual((identity['device'],identity['inode']),(os.fstat(fd).st_dev,os.fstat(fd).st_ino));self.assertEqual(self.probe(),2)
    finally:os.close(fd)
   self.assertTrue(O.operation_lock_is_held(IID));copied=contextvars.copy_context()
  self.assertFalse(O.operation_lock_is_held(IID));self.assertEqual(self.probe(),0)
  with self.assertRaises(InstanceError):copied.run(O.export_operation_lock,IID)
 def test_exception_restores_context_and_releases_kernel_lock(self):
  with self.assertRaisesRegex(RuntimeError,'controlled_cancel'):
   with O.instance_operation_lock(self.state,timeout_seconds=0):raise RuntimeError('controlled_cancel')
  self.assertFalse(O.operation_lock_is_held(IID));self.assertEqual(self.probe(),0)
 def test_replaced_path_mode_and_hardlink_cannot_export(self):
  for case in('replacement','mode','hardlink'):
   with self.subTest(case=case),O.instance_operation_lock(self.state,timeout_seconds=0):
    path=self.state/'operation.lock'
    if case=='replacement':path.unlink();path.write_bytes(b'');path.chmod(0o600)
    elif case=='mode':path.chmod(0o644)
    else:os.link(path,self.state/'extra-link')
    with self.assertRaises(InstanceError):O.export_operation_lock(IID)
   extra=self.state/'extra-link'
   if extra.exists():extra.unlink()
 def test_passed_duplicate_keeps_real_exclusive_lock_after_parent_death(self):
  ready_r,ready_w=os.pipe();release_r,release_w=os.pipe();owner=None
  child='import os,sys\nfd,ready,release=map(int,sys.argv[1:]);os.write(ready,b"ready");os.close(ready);os.read(release,1);os.close(fd);os.close(release)\n'
  parent='import os,subprocess,sys\nfrom pathlib import Path\nfrom xenoid.operation_lock import instance_operation_lock,export_operation_lock\nroot=Path(sys.argv[1]);ready,release=map(int,sys.argv[2:4])\nwith instance_operation_lock(root,timeout_seconds=0):\n fd,_=export_operation_lock(root.name)\n subprocess.Popen([sys.executable,"-B","-c",sys.argv[4],str(fd),str(ready),str(release)],pass_fds=(fd,ready,release),stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n os._exit(0)\n'
  try:
   owner=subprocess.Popen([sys.executable,'-B','-c',parent,str(self.state),str(ready_w),str(release_r),child],pass_fds=(ready_w,release_r),stdout=subprocess.PIPE,stderr=subprocess.PIPE);os.close(ready_w);ready_w=None;os.close(release_r);release_r=None
   with selectors.DefaultSelector()as selector:
    selector.register(ready_r,selectors.EVENT_READ);self.assertTrue(selector.select(5),'child did not acquire inherited descriptor');self.assertEqual(os.read(ready_r,16),b'ready')
   output,error=owner.communicate(timeout=5);self.assertEqual(owner.returncode,0,error);self.assertEqual(self.probe(),2)
   os.write(release_w,b'x');os.close(release_w);release_w=None;end=time.monotonic()+5
   while self.probe()==2 and time.monotonic()<end:time.sleep(0.02)
   self.assertEqual(self.probe(),0)
  finally:
   for fd in(ready_r,ready_w,release_r,release_w):
    if fd is not None:os.close(fd)
   if owner is not None and owner.poll()is None:owner.terminate();owner.communicate(timeout=5)
if __name__=='__main__':unittest.main()
