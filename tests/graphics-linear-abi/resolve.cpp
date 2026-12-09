// Exercise the real dynamic-loader boundary with the actual consumer header.
#define _GNU_SOURCE 1
#include "android_compat.h"
#include "xenoid_linear_gralloc.h"
#include <dlfcn.h>
#include <fcntl.h>
#include <unistd.h>
#include <stdio.h>
#include <stdlib.h>
struct Wire { int version,numFds,numInts,data[9]; };
static_assert(sizeof(Wire)==48,"producer handle ABI");
int main(int argc,char** argv) {
    if(argc!=2) return 2;
    void* dso=dlopen(argv[1],RTLD_NOW|RTLD_LOCAL);
    if(!dso) return 3;
    auto module=static_cast<gralloc_module_t*>(dlsym(dso,"HMI"));
    if(!module) return 4;
    module->common.dso=dso;
    void* symbol=dlsym(module->common.dso,XENOID_LINEAR_GRALLOC_GETTER);
    Dl_info getter_origin{},module_origin{};
    bool same=symbol && dladdr(symbol,&getter_origin) && dladdr(module,&module_origin)
              && getter_origin.dli_fbase==module_origin.dli_fbase;
    char path[]="/tmp/graphics-abi-XXXXXX";
    int fd=mkstemp(path);
    if(fd<0 || ftruncate(fd,4096)!=0) return 5;
    Wire wire{12,1,8,{fd,0x03141592,0,4096,0,0,0,0,0}};
    xenoid_linear_gralloc_info_v1 out{40,1,0,-1,0,0,0,0};
    int rc=-1;
    if(same) rc=reinterpret_cast<xenoid_linear_gralloc_getter_v1>(symbol)(
        module,reinterpret_cast<native_handle_t*>(&wire),HAL_PIXEL_FORMAT_RGBA_8888,16,&out);
    bool accepted=same && rc==0 && out.fd==fd && out.stride_bytes==64
                  && out.allocation_bytes==4096 && out.drm_modifier==0;
    printf("{\"sameElf\":%s,\"accepted\":%s,\"getterRc\":%d}\n",same?"true":"false",accepted?"true":"false",rc);
    close(fd);unlink(path);dlclose(dso);
    return 0;
}
