"""How different two pictures look, as Couchy LPIPS (nodes.py) scores them for
a sweep's difference from reference: the LPIPS distance, with the lpips
package's default network (AlexNet). About 0 for the same picture, and
rising as two pictures look less alike; the same in either order.

Needs torch and the lpips package (the pack's requirements); imported only
when the node runs. The network loads once, on the CPU, and stays loaded: a
score is one pass over two pictures, and the GPU is left to the models the
runs load.
"""

import os
import re
import threading
import warnings

MIN_SIDE = 32  # the smallest picture AlexNet's layers can read

_model = None
_lock = threading.Lock()


def model():
    """The LPIPS network, loaded on the first call."""
    global _model
    with _lock:
        if _model is None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)  # torchvision's on lpips's pretrained=
                import lpips
                import torch
                # lpips loads its own weights with a bare torch.load, which
                # torch 2.6 and later refuse: they default to
                # weights_only=True, and the lpips package ships its weights
                # in the old format. Load them here instead, from the file
                # inside the installed package, which is trusted.
                net = lpips.LPIPS(pretrained=False, net="alex", verbose=False)
                path = os.path.join(os.path.dirname(lpips.__file__), "weights", "v0.1", "alex.pth")
                loaded = net.load_state_dict(torch.load(path, map_location="cpu", weights_only=False), strict=False)
                # Only lin0..lin4 come from the file (lins.N are the same
                # layers again; the rest is torchvision's AlexNet).
                if any(re.match(r"lin\d", k) for k in loaded.missing_keys):
                    raise RuntimeError(f"LPIPS weights at {path} lack {loaded.missing_keys}")
                net = net.eval()
            for p in net.parameters():
                p.requires_grad_(False)
            _model = net
        return _model


def _prepare(image, size):
    """A ComfyUI IMAGE (batch, height, width, channels, 0..1) as the batch
    LPIPS reads (batch, 3, height, width, -1..1), at size (height, width)."""
    import torch.nn.functional as F
    x = image[..., :3].permute(0, 3, 1, 2).float()
    if x.shape[1] == 1:
        x = x.expand(-1, 3, -1, -1)
    if tuple(x.shape[-2:]) != size:
        x = F.interpolate(x, size=size, mode="bilinear", align_corners=False, antialias=True)
    return x.clamp(0, 1) * 2 - 1


def score(image_a, image_b, net=None):
    """The LPIPS distance between two ComfyUI IMAGEs. Pictures of different
    sizes are both scored at the smaller height and the smaller width. A
    batch is scored picture by picture and the mean returned; a batch of one
    is scored against each picture of the other."""
    import torch
    na, nb = image_a.shape[0], image_b.shape[0]
    if na != nb and 1 not in (na, nb):
        raise ValueError(f"Couchy LPIPS can't pair a batch of {na} pictures with a batch of {nb}.")
    size = (min(image_a.shape[1], image_b.shape[1]), min(image_a.shape[2], image_b.shape[2]))
    if min(size) < MIN_SIDE:
        raise ValueError(f"Couchy LPIPS needs pictures at least {MIN_SIDE} pixels on each side.")
    a, b = _prepare(image_a, size), _prepare(image_b, size)
    n = max(na, nb)
    a, b = a.expand(n, -1, -1, -1), b.expand(n, -1, -1, -1)
    net = net or model()
    with torch.no_grad():
        d = net(a.cpu(), b.cpu())
    return float(d.mean())
