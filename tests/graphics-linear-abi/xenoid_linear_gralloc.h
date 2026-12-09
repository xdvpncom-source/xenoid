#ifndef XENOID_LINEAR_GRALLOC_V1_H
#define XENOID_LINEAR_GRALLOC_V1_H
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif
struct gralloc_module_t;
struct native_handle;

#define XENOID_LINEAR_GRALLOC_ABI_VERSION 1u
#define XENOID_LINEAR_GRALLOC_GETTER "gralloc_get_linear_buffer_info_v1"

/* Versioned producer-owned metadata. FDs are borrowed, never transferred.
 * As with gralloc lock/validate APIs, callers supply a valid allocated native
 * handle object. Header checks do not validate arbitrary pointer memory. */
struct xenoid_linear_gralloc_info_v1 {
    uint32_t struct_size;
    uint32_t abi_version;
    uint32_t hal_format;
    int32_t fd;
    uint32_t offset_bytes;
    uint32_t stride_bytes;
    uint64_t allocation_bytes;
    uint64_t drm_modifier;
};
typedef int (*xenoid_linear_gralloc_getter_v1)(
    const struct gralloc_module_t *, const struct native_handle *, int32_t, int32_t,
    struct xenoid_linear_gralloc_info_v1 *);

__attribute__((visibility("default"))) int
gralloc_get_linear_buffer_info_v1(
    const struct gralloc_module_t *module, const struct native_handle *handle,
    int32_t hal_format, int32_t pixel_stride,
    struct xenoid_linear_gralloc_info_v1 *out);

#ifdef __cplusplus
}
static_assert(sizeof(xenoid_linear_gralloc_info_v1)==40,"linear metadata ABI size");
static_assert(offsetof(xenoid_linear_gralloc_info_v1,allocation_bytes)==24,"linear metadata allocation offset");
static_assert(offsetof(xenoid_linear_gralloc_info_v1,drm_modifier)==32,"linear metadata modifier offset");
#else
_Static_assert(sizeof(struct xenoid_linear_gralloc_info_v1)==40,"linear metadata ABI size");
_Static_assert(offsetof(struct xenoid_linear_gralloc_info_v1,allocation_bytes)==24,"linear metadata allocation offset");
_Static_assert(offsetof(struct xenoid_linear_gralloc_info_v1,drm_modifier)==32,"linear metadata modifier offset");
#endif
#endif
