// Controlled module identity for the unchanged published metadata producer.
#include "android_compat.h"
extern "C" {
gralloc_module_t HMI{};
const gralloc_module_t* xenoid_gralloc_owned_module_v1() { return &HMI; }
}
