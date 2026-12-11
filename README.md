# nib2xib

Convert compiled `.nib` files back into editable `.xib` documents.

`nib2xib.py` is a single Python 3 script with no third-party dependencies. It needs macOS with Xcode installed (`ibtool` is used for the macOS conversion and for `--verify`).

## Supported formats

| Input | How it's converted |
|---|---|
| **iOS nibs** in `NIBArchive` format (any modern Xcode), as a flat file or a bundle containing `runtime.nib` / `objects-*.nib` | Decompiled directly into a UIKit `.xib` |
| **Legacy macOS (Cocoa) nibs** stored as `NSKeyedArchiver` plists, as a flat file or a bundle containing `keyedobjects.nib` | Wrapped as an Interface Builder 3 document and upgraded to `.xib` with `ibtool` |

Not supported (the script reports these and skips them):

- macOS nibs in `NIBArchive` format
- legacy iOS nibs stored as `NSKeyedArchiver` plists

## Usage

```sh
# convert every nib in a folder (searched recursively); each .xib is written next to its .nib
./nib2xib.py path/to/MyApp.app

# specific nibs, written to another folder
./nib2xib.py MainWindow.nib Settings~ipad.nib -o xibs/

# also recompile each iOS xib and check it against the original nib
./nib2xib.py path/to/MyApp.app --verify
```

| Option | Description |
|---|---|
| `-o, --output-dir DIR` | Write `.xib` files to `DIR` instead of next to each `.nib` |
| `-f, --force` | Overwrite existing `.xib` files (they are skipped by default) |
| `--binary PATH` | App executable used to guess File's Owner classes (found automatically when the nib is inside an `.app` bundle) |
| `--no-owner` | Don't guess File's Owner classes |
| `--fonts DIR` | Extra folder of `.ttf`/`.otf` files used to look up custom font family names (the nib's own folder is always searched) |
| `--verify` | Recompile each iOS `.xib` with `ibtool` and compare it object by object with the original nib |

## iOS conversion notes

- **What's converted:** the view hierarchy (`UIView`, `UIButton`, `UILabel`, `UIImageView`, `UITextField`, `UIScrollView`, `UITableView`, `UIWindow`, `UIViewController`, custom objects and custom classes), frames, autoresizing masks, Auto Layout constraints, colors (including system colors), fonts, button states, image resources, accessibility settings, and outlet/action connections. Anything the script doesn't know how to convert is listed in its output as `not converted: ...`.
- **File's Owner:** compiled nibs don't record File's Owner's class. When the app binary is available, the script picks the class whose ivars, properties and methods include every outlet and action connected to File's Owner. It only sets the class when the match is unambiguous; otherwise it leaves it blank and says why.
- **`--verify` tolerances:** a few differences come from the current `ibtool`, not from the xib, so `--verify` ignores them:
  - `ibtool` never encodes `contentMode="topLeft"`.
  - It ignores `showsVerticalScrollIndicator` on table views.
  - It always encodes a button font, where older Xcode versions left out the default.
  - It adds a few newer keys with default values.

## macOS conversion notes

Interface Builder 3 can't import user-defined runtime attributes. The script removes them before the upgrade and writes them back into the resulting `.xib`. String, number, boolean and nil values are restored; any other value type is reported.
