# MEDI-Finder Design System — Neumorphic Liquid Glass

**Aesthetic Architecture**: Hybrid **Liquid Glass** (refractive `backdrop-filter: blur() saturate()` outer chrome + specular `1px` top bevels) + **Neumorphism / Soft-UI** (dual-directional extruded interactive controls & concave carved input wells).
**Accessibility**: WCAG 2.1 AA/AAA verified (`17.4:1` primary text Light, `16.2:1` Dark, explicit `1px` boundary rims so controls never rely on low-contrast shadows alone).

## 1. Color & Translucency Tokens

| Token | Light Mode (`#E7F1F0` Porcelain-Seafoam) | Dark Mode (`#07111E` Abyssal Slate) |
| :--- | :--- | :--- |
| `--color-primary` | `#0D6E66` | `#2DD4BF` |
| `--color-foreground` | `#0B1526` | `#F8FAFC` |
| `--color-muted-foreground` | `#334155` | `#CBD5E1` |
| `--glass-bg` | `145deg rgba(252,255,255,0.82 → 0.62)` | `145deg rgba(21,36,61,0.78 → 0.62)` |

## 2. Neumorphic + Optical Elevation Tiers

| Token | Role | Definition (Light) |
| :--- | :--- | :--- |
| `--lg-blur-nav` | Sticky Navbar & Footer | `blur(24px) saturate(185%)` |
| `--lg-blur-card` | Primary Cards & KPI Tiles | `blur(22px) saturate(175%)` |
| `--lg-blur-modal` | Command Dock & Modals | `blur(30px) saturate(195%)` |
| `--neu-raised-sm` | Tactile Chips, Steppers & Outline Buttons | `-3px -3px 8px rgba(255,255,255,0.90), 4px 4px 10px rgba(11,35,50,0.11)` |
| `--neu-raised-card` | Extruded Glass Cards & Result Tiles | `-7px -7px 18px rgba(255,255,255,0.82), 9px 11px 24px rgba(9,32,46,0.11)` |
| `--neu-inset-well` | Recessed Inputs, Clinical Wells & Code Pills | `inset 3px 3px 7px rgba(11,29,46,0.09), inset -3px -3px 7px rgba(255,255,255,0.94)` |
| `--neu-pressed` | Active Tactile Depression (`:active`) | `inset 3px 3px 6px rgba(9,30,42,0.18), inset -2px -2px 5px rgba(255,255,255,0.78)` |

## 3. Typography Hierarchy
- **Display & Controls**: `Plus Jakarta Sans` (`600–800`, `-0.025em` tracking)
- **Clinical Body & Dosages**: `Atkinson Hyperlegible` (`400/700`, `1.58` line-height)
- **Verification Codes & Timers**: `JetBrains Mono` (`600`, `tabular-nums`)
