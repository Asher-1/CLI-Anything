---
name: "cli-anything-acloudviewer"
description: >-
  Command-line interface for ACloudViewer — 3D point cloud and mesh processing via ACloudViewer binary CLI and JSON-RPC, with Colmap-based 3D reconstruction and SIBR image-based rendering pipelines.
---

# cli-anything-acloudviewer

A dual-mode command-line interface for 3D point cloud and mesh processing. Supports 30+ file formats, point cloud processing, mesh operations, Colmap 3D reconstruction, and SIBR dataset preparation. GUI mode controls a running ACloudViewer via JSON-RPC WebSocket; headless mode invokes the ACloudViewer binary in `-SILENT` CLI mode.

## Installation

This CLI is installed as part of the cli-anything-acloudviewer package:

```bash
pip install cli-anything-acloudviewer
```

**Prerequisites:**
- Python 3.10+
- ACloudViewer binary on PATH or set `ACV_BINARY` env var
- For reconstruction: Colmap binary on PATH or set `COLMAP_PATH` env var

### Auto-Install ACloudViewer Binary

If ACloudViewer is not installed, the CLI will **interactively prompt** you to download and install it. You can also use these commands:

```bash
# Check what's installed and what's missing
cli-anything-acloudviewer check

# Auto-install desktop app (detects platform, downloads from GitHub Releases)
cli-anything-acloudviewer install app                    # CPU build (default)
cli-anything-acloudviewer install app --cuda             # CUDA build (driver checked before download)
cli-anything-acloudviewer install app --channel beta      # Latest beta build

# Install from a local .run/.dmg/.exe file (no download needed)
cli-anything-acloudviewer install app --from-file /path/to/ACloudViewer-*.run

# Auto-detect missing components and install everything
cli-anything-acloudviewer install auto

# Optionally install cloudViewer Python package (for Python bindings)
cli-anything-acloudviewer install wheel
cli-anything-acloudviewer install wheel            # CPU-only wheel (default)
cli-anything-acloudviewer install wheel --cuda     # GPU wheel (bundles CUDA runtime; driver checked before download)

# One-line script alternative (Linux / macOS): harness install + check +
# MCP client registration; set ACV_SKIP_CLIENTS=1 to skip registration
curl -LsSf https://raw.githubusercontent.com/Asher-1/CLI-Anything/main/acloudviewer/agent-harness/install.sh | sh

# Register the bundled MCP server with detected AI clients (writes .bak backups)
cli-anything-acloudviewer install clients --all          # every detected client
cli-anything-acloudviewer install clients --dry-run      # preview, no writes
cli-anything-acloudviewer install clients --client codex --client cursor --mode headless
```

### Register MCP Clients

`install clients` detects **Claude Code** (`~/.claude.json`), **Claude
Desktop** (platform `claude_desktop_config.json`), **Codex**
(`~/.codex/config.toml`), and **Cursor** (`~/.cursor/mcp.json`), then merges
one `acloudviewer` entry (`cli-anything-acloudviewer-mcp`) into each client's
own config, saving a `<file>.bak` backup before the first modification.
`--mode auto|gui|headless` selects the backend written into the config;
non-TTY callers (agents, CI) must pass `--all` or `--client`. An invalid
existing config aborts that client instead of being overwritten.

### Source Build, Health Check, and Model Prefetch

```bash
# Review the plan without cloning/building (Linux apt+pyenv script; macOS/Windows conda)
cli-anything-acloudviewer install source --dry-run
cli-anything-acloudviewer install source --branch main --jobs 8 -y

# Health: installation + RPC reachability + AICore registry
cli-anything-acloudviewer --json doctor [--skip-rpc] [--rpc-url ws://...]

# Which tasks can prefetch models headlessly (binary schema is the truth)
cli-anything-acloudviewer --json install models --list
# Prefetch one task through its native DOWNLOAD=1 path
cli-anything-acloudviewer install models --task ocr --image ./page.png
```

`install source` mirrors `docs/guides/compiling_doc`: Linux runs the
repository's idempotent `setup_and_build_acloudviewer_linux.sh` (apt + pyenv,
no conda), macOS/Windows create the `cloudViewer` conda env from `.ci/*.yml`
and configure with `-DBUILD_WITH_CONDA=ON`. `install models` judges
DOWNLOAD support by a zero-side-effect DOWNLOAD parser probe against the
actual binary (prepare-form commands accept the token; the legacy
handleSchemaHelp bridge — multi-view-recon, yolo-track, sam3d — rejects it with
"Unknown argument"), so the verdict follows whatever form the shipped
binary uses and never relies on a hardcoded task list. Old binaries may
answer `--list` rows with a "plugin missing or too old" error instead of a
verdict; that is a version-drift signal, not a DOWNLOAD verdict.

Supported platforms: Ubuntu 18.04-24.04, macOS (ARM64/x86_64), Windows (x86_64).
Download page: https://asher-1.github.io/ACloudViewer/

## Usage

### Basic Commands

```bash
# Show help
cli-anything-acloudviewer --help

# Start interactive REPL mode (general)
cli-anything-acloudviewer

# Show backend info (general)
cli-anything-acloudviewer info

# Run with JSON output (for agent consumption)
cli-anything-acloudviewer --json info
```

### REPL Mode

When invoked without a subcommand, the CLI enters an interactive REPL session:

```bash
cli-anything-acloudviewer  # REPL (general)
# Enter commands interactively with tab-completion and history
```

### Two Backend Modes

| Mode | How it Works | Requirement |
|------|-------------|-------------|
| **GUI** | JSON-RPC WebSocket to running ACloudViewer | ACloudViewer running with JSON-RPC plugin |
| **Headless** | Subprocess: `ACloudViewer -SILENT -O ... -SS ...` | ACloudViewer binary |

### AICore Batch Inference and Plugin Passthrough

Every AICore plugin (RMBG, DeepLSD, RF-DETR, YOLO, YOLO tracking, DA3,
FaceDetect, GKD, OCR, SAM3, LightGlue, FreeSplatter, TRELLIS, LingbotMap,
AnyLabeling, MultiViewRecon, SAM3D, OpenPCDet, QuerySplat, VLX-Seek, WeVisOne,
RAM, RelateAnything) exposes one native batch command. Always ask
the installed binary for the task schema before running it; option names and
defaults are owned by the plugin, not by this harness. `ai list` narrows to
the paired viewer's `aicore.batch` whitelist when run inside an ACloudViewer
source checkout (`ACV_REPO_ROOT` or a working-directory ancestor), so older
viewers are never advertised tasks they cannot run; standalone installs list
every known task.

```bash
cli-anything-acloudviewer --json ai list                 # task -> native command
cli-anything-acloudviewer --json ai schema ocr           # options from the binary
cli-anything-acloudviewer --json ai run ocr \
  --image page-1.png --image page-2.png --out-dir ./ocr-out \
  --option LANG=en --option LAYOUT=true
cli-anything-acloudviewer --json ai run yolo-track \
  --model yolo11n.gguf --option VIDEO=clip.mp4 --option TRACKS_JSON=tracks.json
# Monocular MoGe-2/MoGe-3 take one image; repeat OUT_SIZE for H W (or HxW)
cli-anything-acloudviewer --json ai run multi-view-recon \
  --image photo.jpg --out-dir ./moge-out --model moge3-q8_0.gguf \
  --option OUT_SIZE=731 --option OUT_SIZE=1024 \
  --option RAW_OUTPUT_DIR=raw

# Ordinary or third-party plugin command; --arg keeps legacy argv order
cli-anything-acloudviewer --json plugin run ANIMATION \
  --arg=-FPS --arg=24 --arg=-TOTAL_FRAMES --arg=10
```

`--image`, `--input-dir`, `--input-list`, `--out-dir`, `--model`, `--device`,
`--threads`, and `--download` are shortcuts for the same-named uppercase
option; use one only when `ai schema` lists that key. Every other option goes
through repeatable `--option KEY=VALUE` (JSON values keep their type; repeat a
key for lists). The result is the command's `acloudviewer.aicore.batch/1`
manifest. Both commands run an isolated headless child whenever a local binary
exists; GUI mode falls back to JSON-RPC `aicore.batch` only without one.

MultiViewRecon (`multi-view-recon`) covers VGGT-Omega / Pi3 / Pi4 /
MapAnything / DUSt3R / MoGe-2 / MoGe-3 / LoopMap: one image for monocular
MoGe-2/MoGe-3, 2 for DUSt3R, >=2 for the other families. For MoGe, `OUT_SIZE H W`
(repeat `OUT_SIZE` for H and W, or pass one `HxW` token; also
`OUT_HEIGHT`/`OUT_WIDTH`) resamples the raw heads to that grid; omit it to keep
the patch-aligned input grid (the upstream C ABI default). LoopMap exposes its
adaptive refinement loop (`LOOP_MAX_STEPS`, `LOOP_CUTOFF`, `LOOP_PATIENCE`,
`LOOP_DECODE_STEPS`), the exact F32 profile (`LOOP_F32_ACCURACY`, default 1) and
the chunked memory-efficient schedule (`MEMORY_EFFICIENT`, `CHUNK_TOKENS`,
`HOST_OFFLOAD_ABOVE_PATCHES`, `RETAINED_OUTPUTS=dense|camera|none`); extra
decoded passes are also exported as `pass<K>.*.bin` under `RAW_OUTPUT_DIR`. The
multi-process sequence-parallel schedule is not supported. Schema options come
from `ai schema multi-view-recon`.

## Command Groups

### Check & Install

Installation diagnostics and auto-install commands.

| Command | Description |
|---------|-------------|
| `check` | Check installation status, detect version, suggest fixes |
| `doctor` | Full health check: installation + RPC connectivity + plugin registry |
| `install app` | Download and install ACloudViewer desktop binary |
| `install app --from-file` | Install from a local .run/.dmg/.exe file |
| `install wheel` | Download and install cloudViewer Python wheel |
| `install auto` | Auto-detect missing components and install them |
| `install clients` | Register MCP server with detected AI clients (Claude Code/Desktop, Codex, Cursor) |
| `install clients --remove` | Remove the acloudviewer entry (symmetric undo, `.bak` backup kept) |
| `install source` | One-command source build from `docs/guides/compiling_doc` (Linux apt+pyenv script; macOS/Windows conda) |
| `install models` | Headless AICore model prefetch via native `DOWNLOAD=1`; `--list` shows the prefetch matrix |

### File I/O

File operations and format conversion.

| Command | Description |
|---------|-------------|
| `open` (GUI) | Open a 3D file |
| `export` | Export an entity to file |
| `convert` (headless) | Convert between formats (PLY, PCD, OBJ, STL, LAS, DRC, etc.) |
| `batch-convert` (headless) | Convert all files in a directory |
| `formats` (general) | List supported file formats |
| `clear` (GUI) | Clear all loaded entities |

### Process

Point cloud and mesh processing commands.

| Command | Description |
|---------|-------------|
| `subsample` (headless) | Subsample a point cloud (SPATIAL, RANDOM, OCTREE) |
| `normals` (headless) | Compute normals for a point cloud |
| `icp` (headless) | ICP registration between two point clouds |
| `sor` (headless) | Statistical outlier removal |
| `c2c-dist` (headless) | Compute cloud-to-cloud distances |
| `c2m-dist` (headless) | Compute cloud-to-mesh distances |
| `density` (headless) | Compute local density |
| `curvature` (headless) | Compute curvature (MEAN, GAUSS) |
| `roughness` (headless) | Compute roughness |
| `delaunay` (headless) | Delaunay triangulation (mesh from point cloud) |
| `sample-mesh` (headless) | Sample points from a mesh surface |
| `color-banding` (headless) | Apply color banding along an axis |
| `set-active-sf` (headless) | Set active scalar field |
| `remove-all-sfs` (headless) | Remove all scalar fields |
| `remove-sf` (headless) | Remove a specific scalar field by index |
| `rename-sf` (headless) | Rename a scalar field |
| `sf-arithmetic` (headless) | Unary SF operation (SQRT, ABS, INV, EXP, LOG, etc.) |
| `sf-op` (headless) | Binary SF operation with scalar (ADD, SUB, MULTIPLY, DIVIDE) |
| `coord-to-sf` (headless) | Export coordinate (X/Y/Z) as scalar field |
| `sf-gradient` (headless) | Compute scalar field gradient |
| `filter-sf` (headless) | Filter points by SF value range |
| `sf-color-scale` (headless) | Apply color scale to active SF |
| `sf-to-rgb` (headless) | Convert active SF to RGB colors |
| `octree-normals` (headless) | Compute normals with octree (orient, model options) |
| `orient-normals` (headless) | Orient normals via MST |
| `invert-normals` (headless) | Invert point cloud normals |
| `clear-normals` (headless) | Remove all normals |
| `normals-to-dip` (headless) | Convert normals to dip/dip-direction SFs |
| `normals-to-sfs` (headless) | Convert normals to Nx/Ny/Nz scalar fields |
| `extract-cc` (headless) | Extract connected components |
| `approx-density` (headless) | Approximate point density |
| `feature` (headless) | Geometric features (14 types) |
| `moment` (headless) | 1st order moment |
| `best-fit-plane` (headless) | Best fit plane computation |
| `mesh-volume` (headless) | Compute mesh enclosed volume |
| `extract-vertices` (headless) | Extract mesh vertices to point cloud |
| `flip-triangles` (headless) | Flip mesh triangle normals |
| `merge-clouds` (headless) | Merge multiple point clouds |
| `merge-meshes` (headless) | Merge multiple meshes |
| `remove-rgb` (headless) | Remove RGB colors |
| `remove-scan-grids` (headless) | Remove scan grid info |
| `match-centers` (headless) | Match bounding-box centers |
| `drop-global-shift` (headless) | Remove global coordinate shift |
| `closest-point-set` (headless) | Closest point set between clouds |
| `rasterize` (headless) | 2.5D rasterization |
| `stat-test` (headless) | Statistical outlier test |

### Reconstruct

3D reconstruction commands (uses Colmap binary for SfM/MVS).

| Command | Description |
|---------|-------------|
| `auto` (headless) | Automatic end-to-end reconstruction from images |
| `mesh` (headless) | Reconstruct mesh from point cloud (Delaunay via ACloudViewer) |
| `extract-features` (headless) | Extract features from images |
| `match` (headless) | Match features between images |
| `sparse` (headless) | Run sparse reconstruction / SfM |
| `undistort` (headless) | Undistort images and prepare dense workspace |
| `dense-stereo` (headless) | Run PatchMatch multi-view stereo |
| `fuse` (headless) | Fuse depth maps into a dense point cloud |
| `poisson` (headless) | Poisson surface reconstruction |
| `delaunay-mesh` (headless) | Delaunay meshing with visibility constraints |
| `simplify-mesh` (headless) | Simplify mesh |
| `texture-mesh` (headless) | Texture a mesh from multi-view images |
| `convert-model` (headless) | Convert Colmap model to other formats |
| `analyze-model` (headless) | Analyze a sparse reconstruction model |

### SIBR

SIBR dataset preparation tools for image-based rendering.

| Command | Description |
|---------|-------------|
| `prepare-colmap` (headless) | Prepare Colmap reconstruction for SIBR viewers |
| `texture-mesh` (headless) | Generate textured mesh from SIBR dataset |
| `unwrap-mesh` (headless) | UV-unwrap a mesh for texturing |
| `tonemapper` (headless) | Apply tonemapping to HDR images |
| `align-meshes` (headless) | Align meshes in the dataset |
| `camera-converter` (headless) | Convert camera formats for SIBR |
| `nvm-to-sibr` (headless) | Convert NVM format to SIBR dataset layout |
| `crop-from-center` (headless) | Crop dataset from center coordinates |
| `clipping-planes` (headless) | Compute or apply clipping planes |
| `distord-crop` (headless) | Apply distortion-aware cropping to images |
| `tool` (headless) | Run any SIBR dataset tool by name |

### Scene

Scene tree operations (GUI mode).

| Command | Description |
|---------|-------------|
| `list` (GUI) | List all entities in the scene |
| `info` (GUI) | Show entity details |
| `remove` (GUI) | Remove an entity |
| `show` (GUI) | Make an entity visible |
| `hide` (GUI) | Make an entity hidden |
| `select` (GUI) | Select entities |
| `clear` (GUI) | Clear all entities from scene |

### Entity

Entity manipulation (GUI mode).

| Command | Description |
|---------|-------------|
| `rename` (GUI) | Rename an entity |
| `set-color` (GUI) | Set entity display color (RGB 0-255) |

### Cloud

Point cloud operations on scene entities (GUI mode).

| Command | Description |
|---------|-------------|
| `paint-uniform` (GUI) | Paint all points with a uniform color |
| `paint-by-height` (GUI) | Colorize by height gradient |
| `paint-by-scalar-field` (GUI) | Colorize by a scalar field |
| `get-scalar-fields` (GUI) | List all scalar fields on a cloud |
| `crop` (GUI) | Crop by bounding box |
| `set-active-sf` (GUI) | Set active scalar field by index or name |
| `remove-sf` (GUI) | Remove a scalar field by index or name |
| `remove-all-sfs` (GUI) | Remove all scalar fields |
| `rename-sf` (GUI) | Rename a scalar field |
| `filter-sf` (GUI) | Filter points by scalar field value range |
| `coord-to-sf` (GUI) | Create scalar field from coordinates (X/Y/Z) |
| `remove-rgb` (GUI) | Remove color data |
| `remove-normals` (GUI) | Remove normals |
| `invert-normals` (GUI) | Flip normal directions |
| `merge` (GUI) | Group multiple point clouds |

### Mesh (GUI)

Mesh operations on scene entities (GUI mode).

| Command | Description |
|---------|-------------|
| `simplify` (GUI) | Simplify a triangle mesh (quadric/vertex_clustering) |
| `smooth` (GUI) | Smooth a mesh (laplacian/taubin/simple) |
| `subdivide` (GUI) | Subdivide a mesh (midpoint/loop) |
| `sample-points` (GUI) | Sample points from mesh surface |
| `extract-vertices` (GUI) | Extract mesh vertices as point cloud |
| `flip-triangles` (GUI) | Flip triangle winding order |
| `volume` (GUI) | Compute enclosed volume |
| `merge` (GUI) | Group multiple meshes |

### COLMAP Generic (GUI)

Run any COLMAP subcommand via the JSON-RPC plugin.

| Command | Description |
|---------|-------------|
| `colmap-run` (GUI) | Execute any COLMAP subcommand with arbitrary arguments |

### Transform

Transformation operations.

| Command | Description |
|---------|-------------|
| `apply` (GUI) | Apply 4x4 matrix to entity |
| `apply-file` (headless) | Apply transformation matrix from file |

### View

View control (GUI mode).

| Command | Description |
|---------|-------------|
| `orient` (GUI) | Set camera view orientation (top, front, iso1, etc.) |
| `zoom` (GUI) | Zoom to fit all or a specific entity |
| `refresh` (GUI) | Force display redraw |
| `screenshot` (GUI) | Capture viewport screenshot |
| `camera` (GUI) | Get camera parameters |
| `perspective` (GUI) | Toggle perspective mode (object/viewer) |
| `pointsize` (GUI) | Adjust point display size (+/-) |

### Session

Session management commands.

| Command | Description |
|---------|-------------|
| `status` (general) | Show session status |
| `undo` (general) | Undo last operation |
| `redo` (general) | Redo last undone operation |
| `save` (general) | Save session to file |
| `history` (general) | Show undo history |

## Examples

### Convert Point Cloud Format

```bash
cli-anything-acloudviewer convert input.ply output.pcd
```

The `convert` command handles cross-type conversion automatically:

```bash
# Cloud → Cloud (direct)
cli-anything-acloudviewer convert cloud.ply cloud.las

# Cloud → Mesh (auto Delaunay triangulation)
cli-anything-acloudviewer convert cloud.ply mesh.obj

# Mesh → Cloud (auto sampling 100K points)
cli-anything-acloudviewer convert mesh.obj sampled.pcd
```

Supported cloud export formats use the `ASC` token internally for
`.xyz`, `.csv`, `.txt`, `.pts` (not `ASCII`). The CLI auto-renames
output files when the extension differs from ACloudViewer's default.

### Subsample and Compute Normals

```bash
cli-anything-acloudviewer process subsample input.ply -o sub.ply --voxel-size 0.05
cli-anything-acloudviewer process normals sub.ply -o normals.ply
```

### Batch Convert Directory

```bash
cli-anything-acloudviewer batch-convert ./input/ ./output/ -f .ply
```

### Full 3D Reconstruction Pipeline

```bash
cli-anything-acloudviewer reconstruct auto ./images -w ./workspace --quality high
```

### SIBR Dataset Preparation

```bash
cli-anything-acloudviewer sibr prepare-colmap ./workspace/
cli-anything-acloudviewer sibr texture-mesh ./workspace/
```

## State Management

The CLI maintains session state with:

- **Undo/Redo**: Up to 50 levels of history
- **Session tracking**: Track modifications and operations

## Output Formats

All commands support dual output modes:

- **Human-readable** (default): Tables, colors, formatted text
- **Machine-readable** (`--json` flag): Structured JSON for agent consumption

```bash
# Human output
cli-anything-acloudviewer info

# JSON output for agents
cli-anything-acloudviewer --json info
```

## MCP Server (187 tools)

```bash
cli-anything-acloudviewer-mcp --mode auto
```

The MCP server provides 187 tools across 24 categories for comprehensive 3D point cloud and mesh processing:

**AICore & Generic Plugins (4):** `list_ai_tasks`, `get_ai_schema`, `run_ai_batch`, `run_plugin_command`

**File I/O (5):** `open_file`, `convert_format`, `batch_convert`, `list_formats`, `export_entity`

**Processing (10):** `subsample`, `compute_normals`, `sor_filter`, `crop`, `density`, `curvature`, `roughness`, `color_banding`, `stat_test`, `rasterize`

**Scalar Fields (18):** `set_active_sf`, `remove_all_sfs`, `remove_sf`, `rename_sf`, `sf_arithmetic`, `sf_operation`, `coord_to_sf`, `sf_gradient`, `filter_sf`, `sf_color_scale`, `sf_convert_to_rgb`, `cloud_get_scalar_fields`, `cloud_set_active_sf`, `cloud_remove_sf`, `cloud_remove_all_sfs`, `cloud_rename_sf`, `cloud_filter_sf`, `cloud_coord_to_sf`

**Normals (8):** `octree_normals`, `orient_normals_mst`, `invert_normals`, `clear_normals`, `normals_to_dip`, `normals_to_sfs`, `cloud_remove_normals_gui`, `cloud_invert_normals_gui`

**Distance (2):** `c2c_distance`, `c2m_distance`

**Registration (1):** `icp_registration`

**Geometry (6):** `extract_connected_components`, `approx_density`, `geometric_feature`, `moment`, `best_fit_plane`, `closest_point_set`

**Mesh Reconstruction (2):** `delaunay`, `sample_mesh`

**Mesh Operations (10):** `mesh_volume`, `extract_vertices`, `flip_triangles`, `mesh_simplify`, `mesh_smooth`, `mesh_subdivide`, `mesh_sample_points`, `mesh_extract_vertices_gui`, `mesh_flip_triangles_gui`, `mesh_volume_gui`

**Merge (4):** `merge_clouds`, `merge_meshes`, `cloud_merge_gui`, `mesh_merge_gui`

**Cleanup (5):** `remove_rgb`, `remove_scan_grids`, `match_centers`, `drop_global_shift`, `cloud_remove_rgb`

**Plugin Processing (24):** `pcv`, `compass_export`, `compass_import_fol`, `compass_import_lin`, `compass_p21`, `compass_refit`, `sra`, `csf`, `ransac`, `m3c2`, `canupo`, `facets`, `hough_normals`, `poisson_recon`, `cork_boolean`, `voxfall`, `classify_3dmasc`, `treeiso`, `cloud_layers`, `animation`, `mplane`, `auto_seg`, `manual_seg`, `python_script`

**IO Settings (8):** `draco_settings`, `e57_settings`, `las_settings`, `csv_matrix_settings`, `photoscan_settings`, `mesh_io_settings`, `core_io_settings`, `fbx_settings`

**Colorimetric Segmentation (3):** `color_seg_rgb`, `color_seg_hsv`, `color_seg_scalar`

**PCL Processing (18):** `pcl_sor`, `pcl_normal_estimation`, `pcl_mls`, `pcl_euclidean_cluster`, `pcl_sac_segmentation`, `pcl_region_growing`, `pcl_marching_cubes`, `pcl_greedy_triangulation`, `pcl_poisson_recon`, `pcl_convex_hull`, `pcl_don_segmentation`, `pcl_mincut_segmentation`, `pcl_fast_global_registration`, `pcl_extract_sift`, `pcl_projection_filter`, `pcl_general_filters`, `pcl_template_alignment`, `pcl_correspondence_matching`

**Misc (4):** `g3point`, `volume_25d`, `crop_2d`, `bundler_import`

**Colmap Reconstruction (13):** `colmap_auto_reconstruct`, `colmap_extract_features`, `colmap_match_features`, `colmap_sparse_reconstruct`, `colmap_dense_stereo`, `colmap_stereo_fusion`, `colmap_poisson_mesh`, `colmap_model_converter`, `colmap_undistort`, `colmap_delaunay_mesh`, `colmap_image_texturer`, `colmap_analyze_model`, `colmap_run`

**SIBR Tools (12):** `sibr_viewer`, `sibr_tool`, `sibr_prepare_colmap`, `sibr_texture_mesh`, `sibr_unwrap_mesh`, `sibr_tonemapper`, `sibr_align_meshes`, `sibr_camera_converter`, `sibr_nvm_to_sibr`, `sibr_crop_from_center`, `sibr_clipping_planes`, `sibr_distord_crop`

**Scene GUI (6):** `scene_list`, `scene_info`, `scene_remove`, `scene_set_visible`, `scene_select`, `scene_clear`

**Entity GUI (2):** `entity_rename`, `entity_set_color`

**View GUI (7):** `screenshot`, `get_camera`, `view_set_orientation`, `view_zoom_fit`, `view_refresh`, `view_set_perspective`, `view_set_point_size`

**Cloud Painting GUI (3):** `cloud_paint_uniform`, `cloud_paint_by_height`, `cloud_paint_by_scalar_field`

**Transform (2):** `transform_apply`, `transform_apply_file`

**Utility (2):** `get_info`, `list_rpc_methods`

**Spirula (5):** `spirula_version`, `spirula_devices`, `spirula_train`, `spirula_run`, `spirula_progress`

## For AI Agents

When using this CLI programmatically:

1. **Always use `--json` flag** for parseable output
2. **Check return codes** - 0 for success, non-zero for errors
3. **Parse stderr** for error messages on failure
4. **Use absolute paths** for all file operations
5. **Verify outputs exist** after processing operations

## More Information

- Full documentation: See README.md in the package
- Test coverage: See TEST.md in the package
- Methodology: See HARNESS.md in the cli-anything-plugin

## Version Detection

The `check` command detects the installed version via multiple strategies:
`--version` flag → Qt IFW `maintenancetool li` → `.desktop` file → `CHANGELOG`.
Reported in both text and JSON output (`"version": "3.9.5"`).

## Version

3.9.5
