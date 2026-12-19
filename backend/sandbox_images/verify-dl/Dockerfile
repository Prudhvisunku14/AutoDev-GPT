# devpilot/verify-dl:1: PyTorch (CPU) on top of the machine-learning image. Built by `devpilot setup --stack python-dl`.
FROM devpilot/verify-ml:1
USER 0:0
# The CPU build from PyTorch's own index: the default wheels on PyPI bring several GB of CUDA libraries nothing here can use.
RUN python -m pip install --only-binary=:all: --index-url https://download.pytorch.org/whl/cpu --extra-index-url https://pypi.org/simple torch torchvision
USER 65534:65534
WORKDIR /workspace
