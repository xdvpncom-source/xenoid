#!/usr/bin/env python3
"""Explicit optional catalog using the unchanged core ArtifactBuilder."""
import argparse,json,sys
from pathlib import Path
sys.dont_write_bytecode=True
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'src'))
from xenoid.artifacts import ArtifactBuilder,BuildTarget,OutputSpec
PREFIX='.xenoid/cache/input-component/out/'

def target():
 return BuildTarget(name='inputAddon',command=('addons/input-component/build-native.sh',),
  sources=('scripts/android-sdk-root.sh','native/xenoid-input/xenoid_input.c',
   'addons/input-component/build.py','addons/input-component/build-native.sh',
   'addons/input-component/prepare.py','addons/input-component/input-multitouch.patch',
   'addons/input-component/reference-build.json','addons/input-component/xenoid-multitouch.xml'),
  outputs=(OutputSpec(PREFIX+'xenoid-input',0o755,'AArch64','DYN',64,None,True),
   *(OutputSpec(PREFIX+name,0o644)for name in('xenoid-multitouch.xml','base-source.c',
    'patched-source.c','input-multitouch.patch','build-manifest.json'))),
  output_directory=PREFIX.rstrip('/'),tools=('android',))

def builder(project_root=ROOT):
 return ArtifactBuilder(project_root,catalog={'inputAddon':target()})

def main():
 p=argparse.ArgumentParser(description='Build only the optional input component; no device actions')
 p.add_argument('--force',action='store_true');a=p.parse_args()
 result=builder().ensure(('inputAddon',),force=a.force)
 print(json.dumps(result,sort_keys=True));return 0 if result.get('ok')is True else 1
if __name__=='__main__':raise SystemExit(main())
