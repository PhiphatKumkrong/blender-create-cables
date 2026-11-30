# Cable Weaver

A single-file Blender addon for making cables. Tested on Blender 5.1; written for 4.1+.

Open it from **Add > Cable Weaver**, **Shift+Alt+C**, or the sidebar (**N > Cables**).

## Create Cable

Click on any surface to place the start, click again for the end; more clicks add points along the way. Cable ends leave the surface along its normal. A live panel shows the settings:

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

## Other tools

- **Cables from Edges**: in Edit Mode, each chain of selected edges becomes a cable
- **Hanging Cables Between Objects**: drooping cables between selected objects (chain, or active to all)
- **Edit Selected Cables**: set width / bevel resolution on many cables, or copy the active cable's profile to all

## Install

Edit > Preferences > Add-ons > ▾ menu > **Install from Disk** > pick `cable_weaver.py` > enable it.
