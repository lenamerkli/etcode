# Interactive GUI (Xfce guest)

Use `bash` or the interactive terminal to launch apps on the guest desktop and `interactive_gui` to inspect and operate their windows. The tool is offered to image-capable models. It does not launch or own application processes. You must provide a `window_id` unless the only action is `list_windows()`. When a `window_id` is provided, the tool focuses that window before running the actions.

For `actions`, write comma-separated calls (at most 100 actions and 100,000 characters), for example:

```
screenshot(),click(0.151,0.232,left),type("Hello world!"),press("Return"),screenshot("/tmp/finished.png")
```

You may leave a trailing comma. Actions run sequentially (i.e. `press("w",0.8),move(0,20)` in a game walks, stops and then turns). Every action emits a short line ordered by time, followed by a brief summary line at the end.
Validation happens before anything runs; a bad action (including an unknown X11 keysym) rejects the whole call; a failure mid-sequence stops the remaining actions and returns the already collected output along with the error.

Durations on `press`, `click`, `drag`, and `hover` are each limited to 0–30 seconds and share a separate 600-second total limit per call (independent of `wait`'s 600-second total limit).

## `list_windows`

List all X11 windows. If used it must be the only action. This is the only action that works without a `window_id` and ignores it if set.

```
list_windows()
```

## `screenshot`

Create a screenshot and display it (requires a backend connection). Can be saved at the same time; relative paths are resolved against the home directory, missing parent directories are created automatically, existing files are not overwritten (renamed to `<path>.1`, `<path>.2`, etc.), and files are always saved as PNG even with another or no extension. The output reports the resolved path, any created directories, any rename, and any non-`.png` extension.

```
screenshot("/home/agent/screenshots/0001.png")
```

## `click`

Mouse click (either `left`, `middle` or `right`) at a given location. Location can either be a float between 0.0 (top left) and 1.0 (bottom right) or an integer fraction (spaces around `/` allowed; no floats in fractions). Both are relative to the window size. Formats can be mixed (i.e. a fraction for one part of the coordinate and a float for the other). First is left-right, second value is top-bottom. A duration in seconds (0–30) is optional.

```
click(1.0,0.43,middle),click(0.453,950/1080,right,0.5)
```

## `drag`

Movement while the mouse click is held down. Has four coordinate parameters before the button. Duration in seconds (0–30) is required (0 is allowed).

```
drag(0.4,0.4,0.6,0.6,left,1.0)
```

## `hover`

Mouse hover. Either with two coordinates and an optional duration (0–30) or four coordinates and a required duration (0–30). Focus loss during hover stops the sequence like `drag`.

```
hover(100/1920,400/1080),hover(0.4,0.4,0.6,0.6,1.0)
```

## `move`

For games that look around with the mouse: move the mouse a relative integer amount (`dx`, `dy`, each −1000 to 1000). Start with small deltas, somewhere between 10 and 100. A game's sensitivity and axis varies widely due to factors such as the specific game, settings, window size, and others.

```
move(-12,0)
```

## `scroll`

Scroll a given amount of ticks (−10 to −1 for up, 1 to 10 for down) at a given location.

```
scroll(4,1000/1920,700/1080)
```

## `type`

Type a JSON string of text (1–65,535 characters, no NULs). JSON string escaping and newlines are supported. `type` does not press Enter after the string.

```
type("Her nickname is \"Jane\"")
```

## `press`

Press an X11 keysym or chord, e.g. `Return`, `Escape`, `ctrl+l`. Optionally for a set amount of seconds (0–30). Keysyms are validated before execution.

```
press("Return"),press("w",0.2)
```

## `wait`

Wait for a number of seconds. Each wait is limited to 0–300 seconds and total waiting in a call to 600 seconds (separate from action durations). If the target window loses focus while waiting, waiting continues and the output reports if and when focus was lost and regained.

```
wait(1.5)
```

## `resize`

Resize the window to a given client-area size in pixels (minimum 16×16). Maximized windows are unmaximized first (fails if the window manager refuses); fullscreen windows always fail. Accounts for the window frame and checks against the WM work area. If it overflows the work area, it first tries to move the window on screen and fails otherwise.

```
resize(1920,1080)
```

## Shared desktop and privacy

The agent and the person using the VM viewer share this desktop. Run GUI actions only on the window the user wants controlled. Stop the chat's tool run before taking over; held keys and buttons are released on Stop and focus loss. The tool leaves the app open. There is no automatic handoff, and another input device can still change focus during an action. Screenshots are uploaded to the configured backend, so avoid windows that contain secrets or unrelated private content.
