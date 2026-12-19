# Extendo brand assets

Original artwork for Extendo. The mark shows two connected displays: the main display is an
"E" whose frame opens to the right, and its middle bar runs on into a second, smaller display.

| File | Use |
| --- | --- |
| `extendo-app-icon.svg` | App icon and README logo (gradient tile, light mark) |
| `extendo-logo.svg` | Mark on a transparent background (gradient fill) |
| `extendo-monochrome.svg` | Single-colour mark (`currentColor`) |
| `extendo-symbolic.svg` | GNOME symbolic icon, drawn on a 16 px grid; GNOME recolours it to the theme. Copied to `hosts/linux/gnome-extension/extendo@evan00144.github.io/icons/` |
| `android-adaptive-foreground.svg` | Adaptive icon foreground (108 dp canvas; the mark stays inside the 66 dp safe zone) |
| `android-adaptive-background.svg` | Adaptive icon background |

The Android app uses vector-drawable copies of the adaptive layers in
`apps/android/app/src/main/res/drawable/ic_launcher_{foreground,background}.xml`; the
foreground also serves as the Android 13+ monochrome (themed) icon. If you change the
geometry, update the vector drawables, the extension icon and the SVGs together.

All shapes are plain paths, with no text, fonts, filters or embedded images. The mark is
legible at 16, 24, 48 and 128 px.

## Colours

| Role | Hex |
| --- | --- |
| Primary | `#6366F1` |
| Secondary | `#8B5CF6` |
| Dark | `#0F172A` |
| Light | `#F8FAFC` |

Gradients run from primary (top left) to secondary (bottom right).
