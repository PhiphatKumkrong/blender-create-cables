# Cable Weaver

A single-file Blender addon for making cables. Tested on Blender 5.1; written for 4.1+.

Open it from **Add > Cable Weaver**, **Shift+Alt+C**, or the sidebar (**N > Cables**).

## Create

### Create Cable (click)

Click on any surface to place the start, click again for the end; more clicks add points along the way. Cable ends leave the surface along its normal.

| Key | Action |
|---|---|
| **S** | Width (move mouse, click to confirm, Shift for fine) |
| **D** | Tension: how far the cable leaves the surface before bending |
| **A** | Use the active cable's profile (bevel object + materials) |
| **H** | Twist method (Z-Up / Minimum / Tangent) |
| **Q** | Keep this cable and start another |
| **Backspace** | Undo last point |
| **Enter / Right-click** | Finish |
| **Esc** | Cancel the cable being drawn |

### Draw Cable (freehand)

Hold the left mouse button and draw on surfaces; each stroke becomes a smooth cable.

| Key | Action |
|---|---|
| **S** | Width (also updates the last cable) |
| **D** | Smoothing: higher = fewer control points |
| **F** | Sit on surface (offset by the width) on/off |
| **Backspace** | Remove the last cable |
| **Enter / Right-click / Esc** | Finish |

### Other create tools

- **Cables from Edges**: in Edit Mode, each chain of selected edges becomes a cable
- **Mass Cables Between Faces**: select two or more meshes; cables run from the active mesh's selected faces to the other meshes' selected faces (all faces if none selected). Count, nearest/random pairing, random width and tension, gravity, one bundle or separate objects
- **Hanging Cables Between Objects**: drooping cables between selected objects (chain, or active to all)

## Edit

- **Edit Selected Cables**: width / bevel resolution on many cables, or copy the active cable's profile to all
- **Add Connectors**: select cables, then the connector mesh last. Puts it on both ends (far end flipped) and/or evenly along the cable. Connectors use Follow Path, so they stay attached when you edit the cable
- **Twist into Rope**: wraps 2-12 twisted strands around each cable
- **Add / Remove Hooks**: an empty + Hook modifier on end points (or all points). Remove can keep the hooked shape

## Physics

1. Select cables > **Simulate Cables**: builds a cloth copy with pinned ends and some slack (optionally adds Collision to visible meshes)
2. Press Play and stop on a frame you like
3. **Apply Simulation**: writes that shape back into the cables and removes the copies

## Install

Edit > Preferences > Add-ons > ▾ menu > **Install from Disk** > pick `cable_weaver.py` > enable it.
