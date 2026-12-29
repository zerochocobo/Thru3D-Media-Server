"""VR180 caption plane, adapted from VRPassthroughPlayer projected_subtitles.gdshaderinc.

Coordinates are right, up, forward. Distances are in metres. A baked stereo
video has no runtime head pose, so use the player's desktop reference IPD.
"""
from __future__ import annotations

import math

import numpy as np

IPD_METERS = 0.063


def _rays(u, v, lens):
    """Normalised coordinates in one eye -> unit viewing directions."""
    if lens:
        x, y = (u - .5) * lens, (.5 - v) * lens
        theta = np.hypot(x, y)
        scale = np.sinc(theta / np.pi)
        return x * scale, y * scale, np.cos(theta)
    lon, lat = (u - .5) * np.pi, (.5 - v) * np.pi
    return np.sin(lon) * np.cos(lat), np.sin(lat), np.cos(lon) * np.cos(lat)


def selection_angles(cx, cy, width, fisheye_fov=0.0):
    """Read the selected centre and horizontal angular extent in a square VR180 eye."""
    lens = math.radians(fisheye_fov)
    x, y, z = _rays(cx, cy, lens)
    yaw = math.degrees(math.atan2(x, z))
    pitch = math.degrees(math.asin(np.clip(y, -1., 1.)))
    edges = [_rays(cx + side * width / 2, cy, lens) for side in (-1, 1)]
    fov = math.degrees(math.acos(np.clip(np.dot(*edges), -1., 1.)))
    return yaw, pitch, max(10., min(130., fov))


def _basis(yaw, pitch):
    yaw, pitch = math.radians(yaw), math.radians(pitch)
    cy, sy = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)
    return np.array([[cy, 0., -sy], [-sy*sp, cp, -cy*sp], [sy*cp, sp, cy*cp]])


def _bounds(rect, basis, origin, w, h, lens):
    """Conservative raster bounds for the curved image of a small text patch."""
    x0, y0, x1, y1 = rect
    t = np.linspace(0., 1., 65)
    xs, ys = x0 + (x1-x0)*t, y0 + (y1-y0)*t
    points = np.stack([np.r_[xs, xs, t*0+x0, t*0+x1],
                       np.r_[t*0+y0, t*0+y1, ys, ys], np.ones(4*len(t))])
    x, y, z = basis.T @ (points - origin[:, None])
    if lens:
        radius = min(w, h) / lens
        r = np.hypot(x, y)
        k = radius * np.arctan2(r, z) / np.maximum(r, 1e-8)
        u, v = w*.5 + k*x, h*.5 - k*y
    else:
        if np.any(z <= 0):  # The patch can straddle a pole or the hemisphere edge.
            return 0, 0, w, h
        u = w * (.5 + np.arctan2(x, z)/np.pi)
        v = h * (.5 - np.arctan2(y, np.hypot(x, z))/np.pi)
    return (max(0, math.floor(u.min())-2), max(0, math.floor(v.min())-2),
            min(w, math.ceil(u.max())+2), min(h, math.ceil(v.max())+2))


def project_eye(overlay, size, *, eye_x, distance, fov, yaw, pitch, fisheye_fov=0.0, radius_scale=1.0):
    """Intersect destination pixel rays with the same plane for both eyes.

    Sample premultiplied RGBA to avoid coloured fringes around antialiased glyphs.
    Only the ink's bounding region is remapped. The result is straight RGBA for NV12.
    """
    import cv2

    rgba, left, top = overlay
    h0, w0 = rgba.shape[:2]
    w, h = size
    if max(h0, w0, w) >= 32767 or h0 * w0 > 8_388_608:
        raise ValueError("subtitle exceeds remap size limit")
    focal = .5 * w / math.tan(math.radians(max(1., min(179., fov))) * .5)
    basis = _basis(yaw, pitch)
    origin = basis[:, 0] * (eye_x / max(.1, distance))
    lens = math.radians(fisheye_fov) / radius_scale
    rect = ((left-w*.5-1)/focal, (h*.5-top-h0-1)/focal,
            (left+w0-w*.5+1)/focal, (h*.5-top+1)/focal)
    x0, y0, x1, y1 = _bounds(rect, basis, origin, w, h, lens)
    if x0 >= x1 or y0 >= y1:
        return None
    source = rgba.astype(np.float32)
    source[..., :3] *= source[..., 3:] / 255
    # One output pixel can span several glyph texels. Filter the shared
    # premultiplied ink before sampling it at different phases in the two eyes.
    scale_x, scale_y = (min(w, h),) * 2 if lens else (w, h)

    def kernel(extent):
        texels = focal * (lens or math.pi) / extent
        # Match the extra variance of the destination pixel's box footprint.
        sigma = min(3., math.sqrt(max(0., texels * texels - 1) / 12))
        return 2 * math.ceil(3 * sigma) + 1, sigma

    kx, sx = kernel(scale_x)
    ky, sy = kernel(scale_y)
    if kx > 1 or ky > 1:
        cv2.GaussianBlur(source, (kx, ky), sx, sigmaY=sy, dst=source, borderType=cv2.BORDER_CONSTANT)
    output = np.empty((y1-y0, x1-x0, 4), np.uint8)
    # Bound intermediate buffers even for a near-pole 8K selection.
    stripe = max(1, 262144 // (x1-x0))
    px = np.arange(x0, x1, dtype=np.float32)[None, :] + .5 - w*.5
    u = .5 + px / scale_x
    right, up, normal = basis.astype(np.float32)
    ex, ey, ez = origin.astype(np.float32)
    for start in range(y0, y1, stripe):
        py = np.arange(start, min(start+stripe, y1), dtype=np.float32)[:, None] + .5 - h*.5
        x, y, z = _rays(u, .5 + py / scale_y, lens)
        dz = x*normal[0] + y*normal[1] + z*normal[2]
        t = (1 - ez) / np.maximum(dz, 1e-6)
        mx = (ex + t*(x*right[0] + z*right[2])) * focal + (w*.5-left-.5)
        my = (h*.5-top-.5) - (ey + t*(x*up[0] + y*up[1] + z*up[2])) * focal
        valid = (dz > 1e-6) & (mx >= -1) & (mx < w0) & (my >= -1) & (my < h0)
        if lens:
            valid &= px*px + py*py <= (.5 * min(w,h) * radius_scale)**2
        mx[~valid] = my[~valid] = -2
        try:
            result = cv2.remap(source, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
        except cv2.error as exc:
            raise ValueError("cannot remap subtitle tile") from exc
        result[..., :3] *= 255 / np.maximum(result[..., 3:], 1e-5)
        output[start-y0:start-y0+len(py)] = np.clip(np.rint(result), 0, 255).astype(np.uint8)
    x, y, width, height = cv2.boundingRect(output[..., 3])
    if not width:
        return None
    return np.ascontiguousarray(output[y:y+height, x:x+width]), x0+x, y0+y
