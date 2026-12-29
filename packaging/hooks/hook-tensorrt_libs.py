"""Defer TensorRT DLL selection to build_exe.copy_ort_tensorrt_ep_dependencies.

The default hook copies every GPU-specific builder into both GUI and core
staging trees. The shared onedir package installs only the common libraries
here and obtains the GPU-specific runtime during TensorRT setup.
"""

binaries = []
