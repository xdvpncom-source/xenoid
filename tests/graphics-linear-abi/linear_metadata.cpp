/* Producer-owned linear storage metadata for the legacy software allocator.
 * The raw storage guarantee comes from this module's allocation/mapping path;
 * matching an arbitrary vendor handle magic is not used as that guarantee. */
#ifndef XENOID_MESA_LINEAR_GRALLOC_V1
#error "Build this optional producer only for the Mesa gralloc variant"
#endif
#include "android_compat.h"
#include "xenoid_linear_gralloc.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <sys/stat.h>

extern "C" const gralloc_module_t *xenoid_gralloc_owned_module_v1();

static_assert(sizeof(native_handle_t)==12,"native-handle header ABI");
static_assert(sizeof(int)==4,"native-handle word ABI");

extern "C" int
gralloc_get_linear_buffer_info_v1(
    const gralloc_module_t *module, const native_handle_t *handle,
    int32_t hal_format, int32_t pixel_stride,
    xenoid_linear_gralloc_info_v1 *out)
{
    if (module != xenoid_gralloc_owned_module_v1() || !out ||
        out->struct_size != sizeof(*out) ||
        out->abi_version != XENOID_LINEAR_GRALLOC_ABI_VERSION || !handle ||
        handle->version != sizeof(native_handle_t) ||
        handle->numFds != 1 || handle->numInts != 8)
        return -EINVAL;

    // Wire indexes are pinned by gralloc_priv.h's48-byte LP64 layout.
    const int fd=handle->data[0],magic=handle->data[1],flags=handle->data[2];
    const int size=handle->data[3],offset=handle->data[4],reserved=handle->data[8];
    if (fd<0 || magic!=0x03141592 || flags!=0 || size<=0 || offset!=0 || reserved!=0 ||
        pixel_stride<=0 || (pixel_stride & 1))
        return -EINVAL;
    uint32_t bytes_per_pixel;
    switch (hal_format) {
        case HAL_PIXEL_FORMAT_RGBA_FP16: bytes_per_pixel=8;break;
        case HAL_PIXEL_FORMAT_RGBA_8888:
        case HAL_PIXEL_FORMAT_RGBX_8888:
        case HAL_PIXEL_FORMAT_BGRA_8888:
        case HAL_PIXEL_FORMAT_RGBA_1010102: bytes_per_pixel=4;break;
        case HAL_PIXEL_FORMAT_RGB_888: bytes_per_pixel=3;break;
        case HAL_PIXEL_FORMAT_RGB_565: bytes_per_pixel=2;break;
        case HAL_PIXEL_FORMAT_R_8: bytes_per_pixel=1;break;
        default: return -EINVAL;
    }
    const uint64_t row_bytes=uint64_t(pixel_stride)*bytes_per_pixel;
    if (row_bytes>INT_MAX || row_bytes>uint32_t(size))
        return -EINVAL;
    struct stat st{};
    const int fd_flags=fcntl(fd,F_GETFL);
    if (fd_flags<0 || (fd_flags & O_ACCMODE)!=O_RDWR ||
        fstat(fd,&st)!=0 || !S_ISREG(st.st_mode) || st.st_size<size)
        return -EINVAL;

    const xenoid_linear_gralloc_info_v1 result={
        sizeof(*out),XENOID_LINEAR_GRALLOC_ABI_VERSION,uint32_t(hal_format),fd,
        0,uint32_t(row_bytes),uint64_t(size),UINT64_C(0) // DRM_FORMAT_MOD_LINEAR
    };
    *out=result;
    return 0;
}
