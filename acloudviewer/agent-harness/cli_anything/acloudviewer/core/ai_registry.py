"""Registry of ACloudViewer AICore plugin batch commands.

Only stable command identity and input shape live here. The binary remains the
source of truth for options: ``ai schema`` asks each command for its HELP JSON.
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class AICommand:
    name: str
    command: str
    summary: str
    input_shape: str = "images"


_COMMANDS = (
    AICommand("rmbg", "RMBG_REMOVE", "Foreground extraction / background removal"),
    AICommand("deeplsd", "DEEPLSD_LINES", "Line and wireframe extraction"),
    AICommand("rfdetr", "RFDETR_DETECT", "RF-DETR detection and instance segmentation"),
    AICommand("yolo", "YOLO_PREDICT", "YOLO detect/segment/pose/OBB/classify/depth"),
    AICommand("yolo-track", "YOLO_TRACK", "YOLO multi-object tracking", "video-or-frames"),
    AICommand("da3", "DA3_DEPTH", "Depth Anything 3 depth and reconstruction", "images-or-sets"),
    AICommand("face", "FACE_DETECT", "Face detection, landmarks, analysis and verification"),
    AICommand("gkd", "GKD_KEYPOINTS", "General keypoint detection"),
    AICommand("ocr", "OCR_RECOGNIZE", "OCR text, layout and table (HTML/CSV) recognition"),
    AICommand("sam3", "SAM3_SEGMENT", "SAM3/SAM2 promptable segmentation"),
    AICommand("lightglue", "LIGHTGLUE_MATCH", "SIFT/ALIKED + LightGlue image matching", "image-pairs"),
    AICommand("freesplatter", "FREESPLATTER_RECONSTRUCT", "Multiview 3D Gaussian reconstruction", "image-sets"),
    AICommand("trellis", "TRELLIS_GENERATE", "TRELLIS image-to-3D mesh/GLB generation"),
    AICommand("instantmesh", "INSTANTMESH_GENERATE", "InstantMesh image-to-3D multi-view mesh/GLB generation"),
    AICommand("lingbot-map", "LINGBOT_MAP_RECONSTRUCT", "LingBot RGB sequence/video mapping", "sequence-or-video"),
    AICommand("anylabel", "ANYLABEL_INFER", "qAnyLabeling generic auto-annotation"),
    AICommand("llm", "LLM_GENERATE", "Local LLM/VLM text generation", "text-or-images"),
    AICommand("multi-view-recon", "MULTI_VIEW_RECONSTRUCT", "MultiViewRecon multi-view/monocular reconstruction (MoGe-2/MoGe-3 need 1 image; LoopMap adaptive loop)", "image-sets"),
    AICommand("querysplat", "QUERY_SPLAT", "QuerySplat multiview image-to-3DGS prediction", "image-sets"),
    AICommand("vlx-seek", "VLXSEEK_RUN", "VLX-Seek fine-grained open-vocabulary grounding (detection/grounding/counting/region caption/region OCR)", "images"),
    AICommand("wevisone", "WEVISONE_RUN", "WeVisOne-VL unified visual perception (detection/referring/point/counting/OCR/segmentation/matting/visual prompt/freeform)", "images"),
    AICommand("sam3d", "SAM3D_GENERATE", "SAM3D image-to-3D generation"),
    AICommand("openpcdet", "OPENPCDET_DETECT", "OpenPCDet LiDAR point cloud 3D object detection", "point-clouds"),
    AICommand("ram", "RAM_TAG", "RAM/RAM++ image tagging and Tag2Text captioning"),
    AICommand("relate-anything", "RELATE_ANYTHING_INFER", "RelateAnything scene relations over supplied object boxes", "image-sets"),
)

_BY_NAME = {item.name: item for item in _COMMANDS}
_BY_COMMAND = {item.command: item for item in _COMMANDS}

# The paired ACloudViewer source owns which batch commands actually exist
# (qJSonRPCPlugin's aicore.batch whitelist). Advertising tasks the paired
# viewer cannot run breaks older checkouts, so the listing narrows to that
# whitelist whenever a source tree is detectable; without one (standalone
# harness install) every known task is listed.
_WHITELIST_RELPATH = Path(
    "plugins/core/Standard/qJSonRPCPlugin/src/JsonRPCMethodsAI.cpp")


def _paired_batch_whitelist() -> set[str] | None:
    """Read the aicore.batch whitelist from the paired ACloudViewer source.

    Search ``ACV_REPO_ROOT`` first, then the working directory and its
    parents (CI runs the harness from inside the viewer checkout). Returns
    ``None`` when no source tree is found or the whitelist cannot be parsed,
    keeping the full registry as the fail-open default.
    """
    roots: list[Path] = []
    env_root = os.environ.get("ACV_REPO_ROOT")
    if env_root:
        roots.append(Path(env_root))
    cwd = Path.cwd()
    roots.extend([cwd, *cwd.parents])
    for root in roots:
        source = root / _WHITELIST_RELPATH
        if not source.is_file():
            continue
        try:
            text = source.read_text(encoding="utf-8")
        except OSError:
            return None
        block = re.search(r"kCommands\s*=\s*\{([^}]*)\}", text)
        if not block:
            return None
        return set(re.findall(r'"([A-Z][A-Z0-9_]*)"', block.group(1)))
    return None


def list_ai_commands() -> list[dict]:
    whitelist = _paired_batch_whitelist()
    return [asdict(item) for item in _COMMANDS
            if whitelist is None or item.command in whitelist]


def resolve_ai_command(value: str) -> AICommand:
    key = value.strip()
    item = _BY_NAME.get(key.lower()) or _BY_COMMAND.get(key.lstrip("-").upper())
    if item is None:
        valid = ", ".join(command.name for command in _COMMANDS)
        raise ValueError(f"Unknown AI task '{value}'. Available: {valid}")
    return item
