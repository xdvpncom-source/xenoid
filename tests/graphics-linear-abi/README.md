These are runtime-free dynamic-loader fixtures. xenoid_linear_gralloc.h and
linear_metadata.cpp are byte-identical to the already published corresponding
source (SHA256 b7c9076e5c441d0839dcf827e31ba179a560347453196928fdca39c392da7157
and fe9bf27a5925484cddcfeb1d0ddcc54a32d780ff685919eac0d873a22a29ed2f).
The unchanged producer is compiled into an owned host DSO with a controlled HMI.
The consumer uses its actual header macro, real dlsym/dladdr and a real owned
regular RW file. Tests derive a retired-name consumer header only in temporary
storage. They prove the linkage/metadata contract, not Android GPU support.
No compiled binaries or runtime captures belong in this directory.
