"""TableFormer without OpenCV.

docling's table-structure model imports ``cv2`` for one thing: resizing the page image.
OpenCV's wheel bundles a video and GCC runtime stack that scanners keep flagging, so it
is not installed; this module stands in for it, on torch, which the model needs anyway.

``install()`` gives it to the two TableFormer modules only. Everything else keeps seeing
that there is no OpenCV and takes its own way (docling-core encodes pictures with PIL).
"""

from __future__ import annotations

import importlib
import sys
import types

import numpy as np

INTER_NEAREST, INTER_LINEAR, INTER_CUBIC, INTER_AREA = 0, 1, 2, 3
BORDER_CONSTANT, BORDER_REPLICATE, BORDER_REFLECT, BORDER_DEFAULT = 0, 1, 2, 4
Mat = np.ndarray
ocl = types.SimpleNamespace(setUseOpenCL=lambda on: None)

_USERS = ("docling_ibm_models.tableformer.data_management.functional",
          "docling_ibm_models.tableformer.data_management.tf_predictor")


def setNumThreads(n: int) -> None:  # noqa: N802 — OpenCV's name
    pass


def resize(img: np.ndarray, dsize: tuple[int, int], interpolation: int = INTER_LINEAR) -> np.ndarray:
    """``cv2.resize`` for an (H, W[, C]) image: area averaging when it shrinks, else bilinear."""
    import torch

    if interpolation not in (INTER_AREA, INTER_LINEAR):
        raise NotImplementedError(f"interpolation {interpolation}: TableFormer uses area and bilinear only")
    width, height = dsize
    x = torch.from_numpy(np.ascontiguousarray(img)).to(torch.float64)
    x = x[None, None] if img.ndim == 2 else x.permute(2, 0, 1)[None]
    if interpolation == INTER_AREA and height <= img.shape[0] and width <= img.shape[1]:
        x = _shrink(_shrink(x, height, 2), width, 3)
    else:
        x = torch.nn.functional.interpolate(x, size=(height, width), mode="bilinear", align_corners=False)
    out = (x[0, 0] if img.ndim == 2 else x[0].permute(1, 2, 0)).numpy()
    if img.dtype == np.uint8:
        return np.clip(np.rint(out), 0, 255).astype(np.uint8)
    return out.astype(img.dtype)


def _shrink(x, size: int, dim: int):
    """Each output pixel is the mean of the input pixels it covers, by covered share."""
    import torch

    old = x.shape[dim]
    edges = np.arange(size + 1) * old / size
    lo, hi = edges[:-1, None], edges[1:, None]
    pixel = np.arange(old)[None]
    share = np.clip(np.minimum(hi, pixel + 1) - np.maximum(lo, pixel), 0, None)
    share /= share.sum(axis=1, keepdims=True)
    return torch.tensordot(x, torch.from_numpy(share), dims=([dim], [1])).movedim(-1, dim)


def install() -> None:
    """Import the TableFormer modules with this module as their ``cv2``."""
    if all(name in sys.modules for name in _USERS):
        return
    before = sys.modules.get("cv2")
    sys.modules["cv2"] = sys.modules[__name__]
    try:
        for name in _USERS:
            importlib.import_module(name)
    finally:
        if before is None:
            del sys.modules["cv2"]
        else:
            sys.modules["cv2"] = before
