"""Minimal PP-OCR (detect + recognise) on onnxruntime + numpy + Pillow only.

No opencv, shapely, pyclipper or rapidocr.  Works with PP-OCR v3-v6 ONNX models.

    ocr = TinyPPOCR("det.onnx", "rec.onnx")           # dictionary read from the model metadata
    ocr = TinyPPOCR("det.onnx", "rec.onnx", "dict.txt")  # ... or from a text file
    lines = ocr("receipt.jpg")                        # path, file object or PIL image
    for row in group_rows(lines): print("  ".join(l.text for l in row))

Upside-down text is not detected here; OCRService turns the page around when a reading looks bad.
"""
import sys
from dataclasses import dataclass

import numpy as np
import onnxruntime as ort
from PIL import Image, ImageOps


@dataclass
class Line:
    text: str
    score: float
    box: np.ndarray  # 4x2 corners in original-image pixels: tl, tr, br, bl


class TinyPPOCR:
    def __init__(self, det_path, rec_path, dict_path=None, *, threads=4, max_side=2000,
                 thresh=0.3, box_thresh=0.5, unclip=1.6, min_score=0.5, batch=6):
        self.det, self.rec = _session(det_path, threads), _session(rec_path, threads)
        self.max_side, self.thresh, self.box_thresh = max_side, thresh, box_thresh
        self.unclip, self.min_score, self.batch = unclip, min_score, batch
        if dict_path:
            with open(dict_path, encoding="utf-8") as f:
                chars = f.read().removesuffix("\n").split("\n")
        else:
            chars = self.rec.get_modelmeta().custom_metadata_map["character"].splitlines()
        self.chars = np.array(["", *chars, " "], dtype=object)  # index 0 is the CTC blank

    def __call__(self, image) -> list[Line]:
        if not isinstance(image, Image.Image):
            image = Image.open(image)
        image = ImageOps.exif_transpose(image).convert("RGB")
        scale = min(1.0, self.max_side / max(image.size))
        small = image.resize([max(1, round(s * scale)) for s in image.size], Image.BILINEAR) if scale < 1 else image
        boxes = self.detect(small)
        texts = self.recognise([_crop(small, b) for b in boxes])
        return [Line(t, s, b / scale) for b, (t, s) in zip(boxes, texts) if t and s >= self.min_score]

    # --- detection: DB probability map -> rotated boxes -------------------------------------
    def detect(self, image):
        w, h = image.size
        # The detector misses text on very small images; a thin strip must not grow without limit.
        grow = max(1.0, min(736 / min(w, h), 3 * self.max_side / max(w, h)))
        nw, nh = (max(32, round(s * grow / 32) * 32) for s in (w, h))
        x = _normalise(image.resize((nw, nh), Image.BILINEAR))
        prob = self.det.run(None, {self.det.get_inputs()[0].name: x[None]})[0][0, 0]

        mask = np.pad(prob > self.thresh, ((1, 0), (1, 0)))
        mask = mask[1:, 1:] | mask[:-1, 1:] | mask[1:, :-1] | mask[:-1, :-1]  # 2x2 dilation
        boxes = []
        for points in _components(mask):
            center, axes, size = _min_area_rect(points)
            if min(size) < 3 or _mean_inside(prob, center, axes, size) < self.box_thresh:
                continue
            size = size + 2 * self.unclip * size[0] * size[1] / (2 * size.sum())
            half = axes * size[:, None] / 2
            corners = np.array([center - half[0] - half[1], center + half[0] - half[1],
                                center + half[0] + half[1], center - half[0] + half[1]])
            corners = np.clip(corners * (w / nw, h / nh), 0, (w - 1, h - 1))
            boxes.append(corners)
        return sorted(boxes, key=lambda b: (b[:, 1].mean(), b[:, 0].min()))

    # --- recognition: line crops -> CTC greedy decode ---------------------------------------
    def recognise(self, crops):
        out = [("", 0.0)] * len(crops)
        order = sorted(range(len(crops)), key=lambda i: crops[i].width / crops[i].height)
        name = self.rec.get_inputs()[0].name
        for start in range(0, len(order), self.batch):
            ids = order[start:start + self.batch]
            widths = [max(1, int(np.ceil(48 * crops[i].width / crops[i].height))) for i in ids]
            x = np.zeros((len(ids), 3, 48, max(320, *widths)), np.float32)
            for row, i, width in zip(x, ids, widths):
                row[:, :, :width] = _normalise(crops[i].resize((width, 48), Image.BILINEAR))
            probs = self.rec.run(None, {name: x})[0]
            for i, best, conf in zip(ids, probs.argmax(2), probs.max(2)):
                keep = (best != 0) & (best != np.concatenate(([-1], best[:-1])))
                if keep.any():
                    out[i] = "".join(self.chars[best[keep]]).strip(), float(conf[keep].mean())
        return out


def group_rows(lines, overlap=0.5):
    """Group text boxes that sit on the same printed row, left to right (name / qty / price).

    Rows follow the slant of the text, so a tilted photo keeps a label and its amount together.
    """
    if not lines:
        return []
    boxes = np.array([line.box for line in lines])
    centers, across, down = boxes.mean(1), boxes[:, 1] - boxes[:, 0], boxes[:, 3] - boxes[:, 0]
    widths, heights = np.hypot(*across.T), np.hypot(*down.T)
    longest = np.argsort(widths)[-max(3, len(lines) // 2):]  # short boxes have unreliable angles
    slope = np.median(across[longest, 1] / np.maximum(across[longest, 0], 1))
    levels = centers[:, 1] - slope * centers[:, 0]
    rows = []
    for i in np.argsort(levels):
        if rows and levels[i] - np.mean(levels[rows[-1]]) < overlap * heights[i]:
            rows[-1].append(i)
        else:
            rows.append([i])
    return [[lines[i] for i in sorted(row, key=lambda i: centers[i, 0])] for row in rows]


def _session(path, threads):
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.enable_cpu_mem_arena = False  # inputs vary in size; an arena only inflates memory
    opts.log_severity_level = 3
    return ort.InferenceSession(str(path), opts, providers=["CPUExecutionProvider"])


def _normalise(image):
    """RGB image -> 3xHxW float32 in [-1, 1], BGR order as the models were trained."""
    a = np.asarray(image, np.float32)[:, :, ::-1]
    return (a / 127.5 - 1).transpose(2, 0, 1)


def _components(mask):
    """8-connected components of a boolean mask; yields each one's outline points (N x 2, x-y).

    Works on horizontal runs, which is fast enough in plain Python: a page has a few thousand.
    """
    h, w = mask.shape
    edges = np.diff(np.pad(mask.astype(np.int8), ((0, 0), (1, 1))), axis=1)
    ys, starts = np.nonzero(edges == 1)
    ends = np.nonzero(edges == -1)[1] - 1
    if not len(ys):
        return
    parent = list(range(len(ys)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    # Runs in row y+1 touching run i: those with end >= start-1 and start <= end+1.
    stride = w + 2
    first = np.searchsorted(ys * stride + ends, (ys + 1) * stride + starts - 1, "left")
    last = np.searchsorted(ys * stride + starts, (ys + 1) * stride + ends + 1, "right")
    for i, (a, b) in enumerate(zip(first.tolist(), last.tolist())):
        for j in range(a, b):
            parent[find(j)] = find(i)
    labels = np.array([find(i) for i in range(len(ys))])
    order = np.argsort(labels, kind="stable")
    for ids in np.split(order, np.nonzero(np.diff(labels[order]))[0] + 1):
        yield np.concatenate([np.stack([starts[ids], ys[ids]], 1), np.stack([ends[ids], ys[ids]], 1)])


def _min_area_rect(points):
    """Smallest rotated rectangle -> centre, unit axes (reading direction first), (width, height)."""
    hull = _convex_hull(points).astype(float)
    edge = np.roll(hull, -1, 0) - hull
    length = np.hypot(edge[:, 0], edge[:, 1])
    u = edge[length > 0] / length[length > 0][:, None] if (length > 0).any() else np.array([[1.0, 0.0]])
    v = np.stack([-u[:, 1], u[:, 0]], 1)
    pu, pv = hull @ u.T, hull @ v.T
    i = np.argmin(np.ptp(pu, 0) * np.ptp(pv, 0))
    axes = np.stack([u[i], v[i]])
    size = np.array([np.ptp(pu[:, i]), np.ptp(pv[:, i])])
    center = (pu[:, i].min() + size[0] / 2) * u[i] + (pv[:, i].min() + size[1] / 2) * v[i]
    if abs(axes[0, 0]) < abs(axes[1, 0]):  # make axis 0 the more horizontal one
        axes, size = axes[::-1], size[::-1]
    return center, axes * np.where([[axes[0, 0] < 0], [axes[1, 1] < 0]], -1, 1), size


def _convex_hull(points):
    pts = np.unique(points, axis=0).tolist()
    if len(pts) < 3:
        return np.array(pts)

    def half(seq):
        out = []
        for x, y in seq:
            while len(out) > 1 and ((out[-1][0] - out[-2][0]) * (y - out[-2][1])
                                    <= (out[-1][1] - out[-2][1]) * (x - out[-2][0])):
                out.pop()
            out.append((x, y))
        return out[:-1]

    return np.array(half(pts) + half(pts[::-1]))


def _mean_inside(prob, center, axes, size):
    """Mean probability inside the rotated rectangle."""
    reach = np.abs(axes * size[:, None]).sum(0) / 2
    x0, y0 = np.maximum(np.floor(center - reach), 0).astype(int)
    x1, y1 = np.ceil(center + reach).astype(int) + 1
    window = prob[y0:y1, x0:x1]
    yy, xx = np.mgrid[y0:y0 + window.shape[0], x0:x0 + window.shape[1]]
    rel = np.stack([xx - center[0], yy - center[1]], -1) @ axes.T
    inside = (np.abs(rel) <= size / 2 + 0.5).all(-1)
    return window[inside].mean() if inside.any() else 0.0


def _crop(image, box):
    """Straighten one rotated box; tall boxes (vertical text) are turned on their side."""
    tl, tr, br, bl = box
    w = max(1, round(max(np.hypot(*(tr - tl)), np.hypot(*(br - bl)))))
    h = max(1, round(max(np.hypot(*(bl - tl)), np.hypot(*(br - tr)))))
    crop = image.transform((w, h), Image.QUAD, [*tl, *bl, *br, *tr], Image.BICUBIC)
    return crop.transpose(Image.ROTATE_90) if h >= 1.5 * w else crop


if __name__ == "__main__":
    if len(sys.argv) not in (4, 5):
        sys.exit("usage: python tiny_ppocr.py IMAGE DET.onnx REC.onnx [DICT.txt]")
    for r in group_rows(TinyPPOCR(*sys.argv[2:])(sys.argv[1])):
        print("  ".join(l.text for l in r))
