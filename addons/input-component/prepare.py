"""Reconstruct the reviewed optional source in a new private directory only."""
import argparse,hashlib,json,os,re,shutil,stat,subprocess,tempfile
from pathlib import Path
D=Path(__file__).resolve().parent
PATCH=D/'input-multitouch.patch'
BASE_SHA256='a4314442f39a59e2c9fd5eaac13b2aae0f09da330e5697ab4459c533d47892f2'
PATCH_SHA256='7013abf0659e8939a4575ec5cd0535ae77908a6aac9dc10f995f31b5812ae2aa'
PATCHED_SHA256='deaddcc61cb90196f4408ce6f51290fbc7bd3f763c27d6a9f7d57c73d94d0bcb'
def sha(b):return hashlib.sha256(b).hexdigest()
def need(v,c):
 if not v:raise RuntimeError('input_addon_'+c)
def prepare_source(source,directory):
 source=Path(source);directory=Path(directory);original=source.read_bytes();delta=PATCH.read_bytes()
 need(sha(original)==BASE_SHA256,'base_source_changed');need(sha(delta)==PATCH_SHA256,'patch_changed')
 need(source.resolve(strict=True)==source and stat.S_ISREG(source.lstat().st_mode),'source_path')
 root=source.parents[2];need(directory.is_absolute()and directory!=root and root not in directory.parents,'private_output_required')
 directory.mkdir(mode=0o700,parents=False,exist_ok=False);target=directory/'xenoid_input.c';target.write_bytes(original);target.chmod(0o600)
 result=subprocess.run(['patch','--batch','--forward','--fuzz=0','-p1','--input',str(PATCH)],cwd=directory,capture_output=True,timeout=30,check=False)
 need(result.returncode==0,'patch_failed');need(sha(target.read_bytes())==PATCHED_SHA256,'patched_source_changed');need(source.read_bytes()==original,'canonical_source_changed');return target

BINARY_SHA256='27e1c17c9a6d321bee061c6320b7de4e9e7824041f4755dc6c84ffc563a80ea5'
XML_SHA256='e971e995dbfa0ca11b3552883c173af2905d8130881a1fc12f28ba9ce3325159'
REFERENCE_SHA256='f785d742cbfdece9e3a2f5dc390d374dbf47e9213c91d08cbddc814af08aff73'
FLAGS=['-std=c11','-O2','-Wall','-Wextra','-Werror','-fstack-protector-strong','-D_FORTIFY_SOURCE=2']

def build(cc,ndk):
 root=D.parents[1];canonical=root/'native/xenoid-input/xenoid_input.c';before=canonical.read_bytes()
 revision=(Path(ndk)/'source.properties').read_text()
 need(re.search(r'^Pkg.Revision\s*=\s*27\.2\.12479018\s*$',revision,re.M)is not None,'ndk_version')
 xml=(D/'xenoid-multitouch.xml').read_bytes();reference=(D/'reference-build.json').read_bytes()
 need(sha(xml)==XML_SHA256 and sha(reference)==REFERENCE_SHA256,'metadata_changed')
 info=json.loads(reference);need(info['flags']==FLAGS and info['target']=='aarch64-linux-android21','reference_recipe_changed')
 version=subprocess.run([str(cc),'--version'],capture_output=True,timeout=10,check=False)
 need(version.returncode==0 and len(version.stdout)<=16384 and len(version.stderr)<=16384,'compiler_identity')
 with tempfile.TemporaryDirectory(prefix='input-addon-build-')as tmp:
  temp=Path(tmp).resolve();prepared=prepare_source(canonical,temp/'source');binary=temp/'xenoid-input'
  result=subprocess.run([str(cc),*FLAGS,str(prepared),'-o',str(binary)],capture_output=True,timeout=60,check=False)
  need(result.returncode==0,'compile_failed');data=binary.read_bytes();need(len(data)==42136 and sha(data)==BINARY_SHA256,'binary_changed')
  # The reference manifest describes the reviewed build, not a forged report of
  # the current compiler path. ArtifactBuilder separately binds this invocation's
  # actual tool identity; only digests, never --version text, leave the helper.
  outputs={'xenoid-input':(data,0o755),'xenoid-multitouch.xml':(xml,0o644),
   'base-source.c':(before,0o644),'patched-source.c':(prepared.read_bytes(),0o644),
   'input-multitouch.patch':(PATCH.read_bytes(),0o644),'build-manifest.json':(reference,0o644)}
  output=root/'.xenoid/cache/input-component/out';output.mkdir(mode=0o700,parents=True,exist_ok=True)
  need(output.resolve(strict=True)==output and stat.S_ISDIR(output.lstat().st_mode),'output_path')
  for name,(raw,mode)in outputs.items():
   target=output/name
   need(not target.is_symlink(),'output_alias')
   fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_NOFOLLOW,mode)
   with os.fdopen(fd,'wb')as stream:
    info=os.fstat(stream.fileno());path_info=target.lstat()
    need(stat.S_ISREG(info.st_mode)and info.st_uid==os.geteuid()and info.st_nlink==1
     and (info.st_dev,info.st_ino)==(path_info.st_dev,path_info.st_ino),'output_file_trust')
    os.ftruncate(stream.fileno(),0);os.fchmod(stream.fileno(),mode)
    stream.write(raw);stream.flush();os.fsync(stream.fileno())
   need(target.read_bytes()==raw,'output_readback')
  need(canonical.read_bytes()==before,'canonical_source_changed')
 return {'schema':'dev.xenoid.input-addon-rebuild/v1','ok':True,'binarySha256':BINARY_SHA256,
  'referenceBuildManifestSha256':REFERENCE_SHA256,'observedCompilerVersionSha256':sha(version.stdout),
  'canonicalRuntimeInputsChanged':False,'runtimeTested':False}

def main():
 p=argparse.ArgumentParser(description='Rebuild only the optional input artifact through ArtifactBuilder')
 p.add_argument('--cc',required=True);p.add_argument('--ndk',required=True);a=p.parse_args()
 try:result=build(Path(a.cc),Path(a.ndk))
 except Exception as error:
  code=str(error);code=code if re.fullmatch(r'input_addon_[a-z0-9_]{1,100}',code)else'input_addon_build_failed'
  print(json.dumps({'schema':'dev.xenoid.input-addon-rebuild/v1','ok':False,'code':code},sort_keys=True));return 1
 print(json.dumps(result,sort_keys=True));return 0
if __name__=='__main__':raise SystemExit(main())
