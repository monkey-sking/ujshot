"""Pure Pillow vertical long-screenshot stitching for scrollable iOS views.

Works exclusively on RGB image data (no simulator/device dependencies) so it is
fast to unit-test with synthetic images. Pillow is an optional `[diff]` extra:
when absent, callers check ``pillow_available()`` and degrade to a single shot.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence, Tuple


def pillow_available() -> bool:
    """Return True if Pillow can be imported."""
    try:
        from PIL import Image  # noqa: F401
        return True
    except ImportError:
        return False


@dataclass
class FrameSlice:
    """Maps a vertical pixel span from one captured frame into the stitched canvas."""

    frame_index: int
    src_y_start: int
    src_y_end: int
    dst_y_start: int


@dataclass
class StitchResult:
    """Output of ``stitch_images`` / ``stitch_files``."""

    image: Any
    frames_used: int
    header_height: int
    footer_height: int
    frame_height: int = 0
    slices: List[FrameSlice] = field(default_factory=list)
    skipped_frames: int = 0
    no_overlap_fallbacks: int = 0


def _bilinear_filter(Image):
    resampling = getattr(Image, "Resampling", None)
    if resampling is not None and hasattr(resampling, "BILINEAR"):
        return resampling.BILINEAR
    return getattr(Image, "BILINEAR", 2)


def _row_max_diff(bytes_a: bytes, bytes_b: bytes, row_idx: int, width: int) -> int:
    start = row_idx * width
    end = start + width
    ra = bytes_a[start:end]
    rb = bytes_b[start:end]
    if ra == rb:
        return 0
    # Fast per-byte max diff in pure Python
    return max(abs(x - y) for x, y in zip(ra, rb))


def detect_fixed_chrome(
    frames: Sequence[Any],
    max_row_diff: int = 3,
) -> Tuple[int, int]:
    """Detect fixed header and footer row counts identical across all frames.

    Returns ``(header_height, footer_height)``. If all rows match across all
    frames (no scrolling occurred), returns ``(H, 0)``.
    """
    if len(frames) < 2:
        return 0, 0

    from PIL import ImageChops

    w, h = frames[0].size
    if w <= 0 or h <= 0:
        return 0, 0

    base = frames[0].convert("RGB")
    diffs = []
    for f in frames[1:]:
        if f.size != (w, h):
            raise ValueError(f"Frame size mismatch: expected {(w, h)}, got {f.size}")
        diffs.append(ImageChops.difference(base, f.convert("RGB")).convert("L").tobytes())

    # Scan top-down for fixed header
    header_h = 0
    for y in range(h):
        start = y * w
        end = start + w
        same = True
        for dbytes in diffs:
            row = dbytes[start:end]
            if any(px > max_row_diff for px in row):
                same = False
                break
        if not same:
            break
        header_h += 1

    if header_h >= h:
        return h, 0

    # Scan bottom-up for fixed footer
    footer_h = 0
    for y in range(h - 1, header_h - 1, -1):
        start = y * w
        end = start + w
        same = True
        for dbytes in diffs:
            row = dbytes[start:end]
            if any(px > max_row_diff for px in row):
                same = False
                break
        if not same:
            break
        footer_h += 1

    if header_h + footer_h >= h:
        return h, 0

    return header_h, footer_h


def _row_signatures(strip: Any, sig_w: int = 8) -> Tuple[List[bytes], List[int]]:
    """Compute compact grayscale row signatures and per-row edge/contrast scores."""
    from PIL import Image

    _, sh = strip.size
    thumb = strip.convert("L").resize((sig_w, sh), _bilinear_filter(Image))
    raw = thumb.tobytes()
    rows = [raw[y * sig_w : (y + 1) * sig_w] for y in range(sh)]

    scores: List[int] = []
    for y, r in enumerate(rows):
        h_span = max(r) - min(r)
        if y > 0:
            pr = rows[y - 1]
            v_diff = sum(abs(a - b) for a, b in zip(r, pr))
        else:
            v_diff = 0
        scores.append(h_span + v_diff)
    return rows, scores


def _pick_anchors(scores: List[int], sh: int, min_overlap: int) -> List[int]:
    """Select well-distributed high-contrast row indices across [0, sh)."""
    anchors: List[int] = []
    seen = set()

    # Ensure the smallest valid overlap window [0, min_overlap) has several anchors.
    early_step = max(1, min_overlap // 4)
    early_scored = sorted(range(min(min_overlap, sh)), key=lambda y: scores[y], reverse=True)
    for y in early_scored[:3]:
        if y not in seen:
            seen.add(y)
            anchors.append(y)
    for y in range(0, min(min_overlap, sh), early_step):
        if y not in seen:
            seen.add(y)
            anchors.append(y)

    # Add top-contrast anchors from stratified bands across the full height.
    bands = 10
    band_h = max(1, sh // bands)
    for b in range(bands):
        lo = b * band_h
        hi = sh if b == bands - 1 else min(sh, (b + 1) * band_h)
        if lo >= hi:
            continue
        best_y = max(range(lo, hi), key=lambda y: scores[y])
        if best_y not in seen:
            seen.add(best_y)
            anchors.append(best_y)
        mid_y = (lo + hi) // 2
        if mid_y not in seen:
            seen.add(mid_y)
            anchors.append(mid_y)

    anchors.sort()
    return anchors


def _verify_overlap(
    strip_a: Any,
    strip_b: Any,
    d: int,
    diff_threshold_pct: float = 2.0,
    mean_threshold: float = 4.0,
) -> Optional[Tuple[float, float, bool]]:
    """Verify overlap between strip_a[d:SH] and strip_b[0:SH-d] at full resolution.

    Returns ``(diff_pct, mean_diff, is_informative)`` when accepted, or ``None``.
    """
    from PIL import ImageChops

    w, sh = strip_a.size
    overlap = sh - d
    if overlap <= 0:
        return None
    crop_a = strip_a.crop((0, d, w, sh))
    crop_b = strip_b.crop((0, 0, w, overlap))
    diff_l = ImageChops.difference(crop_a, crop_b).convert("L")
    hist = diff_l.histogram()
    total_px = w * overlap
    if total_px <= 0:
        return None
    diff_pct = sum(hist[12:]) / total_px * 100.0
    mean_diff = sum(i * c for i, c in enumerate(hist)) / total_px
    if diff_pct > diff_threshold_pct or mean_diff > mean_threshold:
        return None
    lo, hi = crop_b.convert("L").getextrema()
    informative = (hi - lo) > 4
    return diff_pct, mean_diff, informative


def _search_shift(
    strip_a: Any,
    strip_b: Any,
    min_overlap: int,
    max_candidates: int = 16,
) -> Optional[Tuple[int, float, bool]]:
    """Find best offset ``d >= 0`` where ``strip_a[d:SH] ~= strip_b[0:SH-d]``.

    Returns ``(d, diff_pct, informative)`` or ``None`` if no valid match found.
    """
    _, sh = strip_a.size
    if sh < min_overlap:
        min_overlap = max(1, sh)

    rows_a, _ = _row_signatures(strip_a)
    rows_b, scores_b = _row_signatures(strip_b)
    anchors = _pick_anchors(scores_b, sh, min_overlap)

    scored_ds: List[Tuple[float, int, int]] = []
    max_d = sh - min_overlap
    for d in range(0, max_d + 1):
        overlap = sh - d
        total_err = 0
        used = 0
        info_hits = 0
        for r in anchors:
            if r >= overlap:
                break
            ra = rows_a[d + r]
            rb = rows_b[r]
            if ra != rb:
                total_err += sum(abs(x - y) for x, y in zip(ra, rb))
            used += 1
            if scores_b[r] > 6:
                info_hits += 1
        if used == 0:
            continue
        mean_err = total_err / (used * 8.0)
        if mean_err <= 8.0:
            # Prefer low error, informative rows, and larger overlap (smaller d)
            scored_ds.append((round(mean_err, 2), 0 if info_hits > 0 else 1, d))

    scored_ds.sort()
    cand_ds = [0]
    seen_d = {0}
    for _, _, d in scored_ds:
        if d not in seen_d:
            seen_d.add(d)
            cand_ds.append(d)
            if len(cand_ds) >= max_candidates + 1:
                break

    # Always verify d=0 first (no scroll / identical strip)
    res0 = _verify_overlap(strip_a, strip_b, 0)
    if res0 is not None and res0[0] < 0.5:
        return 0, res0[0], res0[2]

    accepted: List[Tuple[int, float, int, float, bool]] = []
    for d in cand_ds:
        if d == 0:
            continue
        ver = _verify_overlap(strip_a, strip_b, d)
        if ver is not None:
            diff_pct, mean_diff, informative = ver
            accepted.append((
                0 if informative else 1,
                round(diff_pct, 1),
                d,
                mean_diff,
                informative,
            ))

    if not accepted:
        return None
    accepted.sort()
    _, _, best_d, _, best_info = accepted[0]
    best_ver = _verify_overlap(strip_a, strip_b, best_d)
    return best_d, (best_ver[0] if best_ver else 0.0), best_info


def find_vertical_overlap(
    strip_a: Any,
    strip_b: Any,
) -> Tuple[Optional[int], bool]:
    """Determine vertical overlap between consecutive scrolling strips.

    Returns ``(overlap_px, is_backward_bounce)``:
    - ``overlap_px == SH`` when no forward movement occurred.
    - ``0 < overlap_px < SH`` when ``strip_b`` advances below ``strip_a``.
    - ``(None, True)`` when ``strip_b`` bounced backwards relative to ``strip_a``.
    - ``(None, False)`` when no reliable overlap was found.
    """
    w, sh = strip_a.size
    if strip_b.size != (w, sh):
        raise ValueError(f"Strip size mismatch: expected {(w, sh)}, got {strip_b.size}")
    if sh <= 0:
        return 0, False

    min_overlap = max(8, min(32, sh // 8))
    forward = _search_shift(strip_a, strip_b, min_overlap=min_overlap)
    if forward is not None:
        d, _, _ = forward
        return sh - d, False

    # Check if the scroll view bounced slightly backwards (strip_b higher than strip_a)
    backward = _search_shift(strip_b, strip_a, min_overlap=min_overlap)
    if backward is not None:
        d_back, _, _ = backward
        if d_back > 0:
            return None, True

    return None, False


def stitch_images(frames: Sequence[Any]) -> StitchResult:
    """Stitch ordered viewport frames into a single tall RGB image."""
    if not frames:
        raise ValueError("stitch_images requires at least one frame")

    from PIL import Image

    rgb_frames = [f.convert("RGB") for f in frames]
    w, h = rgb_frames[0].size
    for idx, f in enumerate(rgb_frames[1:], 1):
        if f.size != (w, h):
            raise ValueError(f"Frame {idx} size {f.size} differs from frame 0 {(w, h)}")

    if len(rgb_frames) == 1:
        return StitchResult(
            image=rgb_frames[0].copy(),
            frames_used=1,
            header_height=0,
            footer_height=0,
            frame_height=h,
            slices=[FrameSlice(frame_index=0, src_y_start=0, src_y_end=h, dst_y_start=0)],
        )

    header_h, footer_h = detect_fixed_chrome(rgb_frames)
    if header_h >= h or header_h + footer_h >= h:
        # All frames are identical across the full screen
        return StitchResult(
            image=rgb_frames[0].copy(),
            frames_used=1,
            header_height=0,
            footer_height=0,
            frame_height=h,
            slices=[FrameSlice(frame_index=0, src_y_start=0, src_y_end=h, dst_y_start=0)],
            skipped_frames=len(rgb_frames) - 1,
        )

    body_end = h - footer_h
    sh = body_end - header_h
    strips = [f.crop((0, header_h, w, body_end)) for f in rgb_frames]

    chunks: List[Tuple[int, int, Any]] = [(0, header_h, strips[0])]
    last_strip = strips[0]
    frames_used = 1
    skipped = 0
    fallbacks = 0

    for idx in range(1, len(strips)):
        curr = strips[idx]
        overlap, bounced = find_vertical_overlap(last_strip, curr)
        if bounced:
            skipped += 1
            continue
        if overlap is None:
            # No overlap found (e.g. scrollRatio > scrollable height): append full strip
            fallbacks += 1
            chunks.append((idx, header_h, curr))
            last_strip = curr
            frames_used += 1
            continue
        if overlap >= sh:
            # No forward movement
            skipped += 1
            continue
        new_chunk = curr.crop((0, overlap, w, sh))
        chunks.append((idx, header_h + overlap, new_chunk))
        last_strip = curr
        frames_used += 1

    body_h = sum(c.size[1] for _, _, c in chunks)
    total_h = header_h + body_h + footer_h
    out = Image.new("RGB", (w, total_h))

    slices: List[FrameSlice] = []
    if header_h > 0:
        out.paste(rgb_frames[0].crop((0, 0, w, header_h)), (0, 0))
        slices.append(FrameSlice(frame_index=0, src_y_start=0, src_y_end=header_h, dst_y_start=0))

    cur_y = header_h
    for frame_idx, src_y_start, chunk in chunks:
        ch = chunk.size[1]
        out.paste(chunk, (0, cur_y))
        slices.append(FrameSlice(
            frame_index=frame_idx,
            src_y_start=src_y_start,
            src_y_end=src_y_start + ch,
            dst_y_start=cur_y,
        ))
        cur_y += ch

    if footer_h > 0:
        out.paste(rgb_frames[0].crop((0, body_end, w, h)), (0, cur_y))
        slices.append(FrameSlice(frame_index=0, src_y_start=body_end, src_y_end=h, dst_y_start=cur_y))

    return StitchResult(
        image=out,
        frames_used=frames_used,
        header_height=header_h,
        footer_height=footer_h,
        frame_height=h,
        slices=slices,
        skipped_frames=skipped,
        no_overlap_fallbacks=fallbacks,
    )


def stitch_files(paths: Sequence[str], out_path: str) -> StitchResult:
    """Load PNGs from ``paths``, stitch vertically, and save to ``out_path``."""
    from PIL import Image

    if not paths:
        raise ValueError("stitch_files requires at least one image path")
    frames = []
    for p in paths:
        with Image.open(p) as im:
            frames.append(im.convert("RGB"))
    result = stitch_images(frames)
    result.image.save(out_path, format="PNG")
    return result
