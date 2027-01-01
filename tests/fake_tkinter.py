"""
A tiny stand-in for tkinter so GUI logic can be tested without a screen (e.g. on a build server).
It only models what the app's logic depends on: variables, Text contents, Treeview rows, tags, styles.
"""
import types


class _W:
    def __init__(self, *a, **k):
        self._opts = dict(k)
        self._binds = {}
        self.master = a[0] if a else None

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *a, **k: None

    def bind(self, ev, fn, add=None):
        was = self._binds.get(ev) if add else None        # add="+": the ones before it stay
        self._binds[ev] = (lambda e: (was(e), fn(e))[1]) if was else fn

    def pack(self, *a, **k):  # real method so subclasses can call super().pack()
        self._pack = k

    def config(self, **k):
        self._opts.update(k)

    configure = config

    def cget(self, k):
        return self._opts.get(k, "")

    def winfo_rootx(self):
        return 0

    winfo_rooty = winfo_width = winfo_height = winfo_rootx

    def winfo_toplevel(self):
        return self

    def winfo_children(self):
        return []


class Tk(_W):
    def after(self, ms, fn):
        pass


class Toplevel(_W):
    def destroy(self):  # real method so subclasses can call super().destroy()
        pass


class Frame(_W):
    def destroy(self):
        pass


class Wm:
    """The window side of a widget: tkinter.Wm (a Frame that's also a window, wm manage)."""


class Label(_W):
    pass


class Text(_W):
    def __init__(self, *a, **k):
        super().__init__()
        self.s, self.mod = "", False

    def insert(self, index, t, *tags):
        self.s = t + self.s if index == "1.0" else self.s + t
        self.mod = True

    def delete(self, a, b=None):
        self.s = ""

    def get(self, a, b=None):
        return self.s

    def edit_modified(self, v=None):
        if v is None:
            return self.mod
        self.mod = v


class _Var:
    D = None

    def __init__(self, value=None):
        self.v = self.D if value is None else value
        self._traces = []

    def get(self):
        return self.v

    def set(self, v):
        self.v = v
        for fn in self._traces:  # like Tk: write traces run on every set
            fn("", "", "write")

    def trace_add(self, mode, fn):
        self._traces.append(fn)


class StringVar(_Var):
    D = ""


class IntVar(_Var):
    D = 0


class BooleanVar(_Var):
    D = False


class TclError(Exception):
    pass


class Canvas(_W):
    """Records what gets drawn: items[id] = (kind, coords, options)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.items, self._next = {}, 1

    def _add(self, kind, coords, k):
        i = self._next
        self._next += 1
        tags = k.get("tags", ())
        self.items[i] = (kind, coords, dict(k, tags=(tags,) if isinstance(tags, str) else tuple(tags)))
        return i

    def create_line(self, *c, **k):
        return self._add("line", c, k)

    def create_text(self, *c, **k):
        return self._add("text", c, k)

    def create_rectangle(self, *c, **k):
        return self._add("rect", c, k)

    def create_oval(self, *c, **k):
        return self._add("oval", c, k)

    def create_polygon(self, *c, **k):
        return self._add("polygon", c, k)

    def create_image(self, *c, **k):
        return self._add("image", c, k)

    def itemconfigure(self, i, **k):                 # i: one item, or a tag
        for n, item in self.items.items():
            if n == i or i in item[2]["tags"]:
                item[2].update(k)

    def tag_lower(self, *a):
        pass

    def delete(self, tag):
        self.items = {} if tag == "all" else {i: v for i, v in self.items.items() if tag not in v[2]["tags"]}

    def bbox(self, item):
        return (0, 0, 40, 20)

    def winfo_width(self):
        return 700

    def winfo_height(self):
        return 320

    def texts(self):
        return [v[2].get("text") for v in self.items.values() if v[0] == "text"]

    def count(self, kind, tag=None):
        return sum(1 for v in self.items.values() if v[0] == kind and (tag is None or tag in v[2]["tags"]))


class PhotoImage:
    def __init__(self, *a, **k):
        self.opts = k

    def width(self):
        return 128

    height = width

    def subsample(self, *a):
        return self

    zoom = subsample

    def put(self, *a, **k):
        pass


class Listbox(_W):
    """Its lines, which one is picked and where it was put."""
    lines, picked, placed = (), None, None

    def delete(self, *_a):
        self.lines = []

    def insert(self, _at, *lines):
        self.lines = [*self.lines, *lines]

    def selection_set(self, k):
        self.picked = k

    def place(self, **k):
        self.placed = k

    def place_forget(self):
        self.placed = None


# ---- ttk
class Combobox(_W):
    pass


STYLES = {}


class Style:
    def __init__(self, root=None):
        pass

    def theme_use(self, name):
        STYLES["theme"] = name

    def configure(self, name, **k):
        STYLES.setdefault(name, {}).update(k)

    def map(self, name, **k):
        pass

    def layout(self, name, spec=None):
        STYLES.setdefault("layouts", {})[name] = spec

    def element_create(self, name, *a, **k):
        pass


class Notebook(_W):
    def __init__(self, *a, **k):
        super().__init__()
        self.tabs, self.cur = [], 0

    def add(self, w, **k):
        self.tabs.append(w)

    def select(self, tab=None):
        if tab is not None:
            self.cur = tab
        return self.cur

    def index(self, x):
        return x


class Treeview(_W):
    def __init__(self, *a, **k):
        super().__init__()
        # (columns that start with ~ are always empty: the app's space between columns)
        self.cols, self.rows, self.order, self.sel, self.tags = [c for c in k["columns"] if c[0] != "~"], {}, [], (), {}
        self.row_tags, self.parents, self.opened = {}, {}, {}
        self.headings, self.columns, self.images, self.boxes = {}, {}, {}, {}      # (boxes: {row: its box}, the ones with "~tick")
        self.own_tags, self._w, self.tk = (), "tree", self
        self.wide = len(k["columns"])                    # (with the ~ columns)

    def call(self, _w, what, how, tag, rows=None):
        """Tk's own "tag add" and "tag remove", which tkinter has no methods for."""
        assert what == "tag" and how in ("add", "remove")
        for i in self.rows if rows is None else rows:
            self.row_tags[i] = tuple(t for t in self.row_tags[i] if t != tag) + ((tag,) if how == "add" else ())

    def set_children(self, parent, *ids):
        assert sorted(ids) == sorted(self.get_children(parent))
        self.order = [i for i in self.order if i not in set(ids)] + list(ids)

    def bindtags(self, tags=None):
        """The app gives a table with boxes a tag of its own, whose bindings go first (bind_class)."""
        if tags is None:
            return self.own_tags or ("tree", "Treeview", ".", "all")
        self.own_tags = tags

    def bind_class(self, tag, ev, fn):
        self._binds[f"own {ev}"] = fn

    def tag_configure(self, tag, **k):
        self.tags[tag] = k

    def heading(self, cid, **k):
        self.headings.setdefault(cid, {}).update(k)   # like Tk: only the given options change

    def column(self, cid, **k):
        self.columns[cid] = k

    def insert(self, parent, index, iid=None, tags=(), values=(), open=False, image=None, text=""):
        iid = iid or f"I{len(self.order)}"
        assert iid not in self.rows, f"duplicate row id {iid}"
        if len(values) == self.wide and self.wide > len(self.cols):          # with its box
            self.boxes[iid], values = values[-1], values[:len(self.cols)]
        assert len(values) == len(self.cols), f"{len(values)} values for {len(self.cols)} columns"
        assert parent == "" or parent in self.rows, f"no parent row {parent}"
        self.rows[iid] = dict(zip(self.cols, values))
        self.row_tags[iid] = tuple(tags)
        sibs = [i for i in self.order if self.parents[i] == parent] if index != "end" else []
        self.parents[iid], self.opened[iid] = parent, open
        self.order.insert(self.order.index(sibs[index]) if index != "end" and index < len(sibs) else len(self.order), iid)
        if image is not None:
            self.images[iid] = image
        return iid

    def delete(self, *ids):
        for i in ids:
            self.delete(*self.get_children(i))           # like Tk: rows underneath go too
            self.rows.pop(i)
            self.row_tags.pop(i, None)
            self.boxes.pop(i, None)
            self.images.pop(i, None)
            self.parents.pop(i, None)
            self.order.remove(i)
            self.sel = tuple(s for s in self.sel if s != i)

    def parent(self, iid):
        return self.parents[iid]

    def get_children(self, parent=""):
        return [i for i in self.order if self.parents.get(i, "") == parent]

    def identify_row(self, y):          # tests pass the row id itself as e.y
        return y if y in self.rows else ""

    def identify_column(self, x):       # ... and the column id as e.x
        shown = self.cget("displaycolumns")
        shown = self.cols if not shown or "#all" in shown else list(shown)
        return f"#{list(shown).index(x) + 1}" if x in shown else ""

    def set(self, iid, col, value=None):
        if col == "~tick":
            assert iid in self.rows
            if value is not None:
                self.boxes[iid] = value
            return self.boxes.get(iid, "")
        if value is None:
            return self.rows[iid][col]
        self.rows[iid][col] = value

    def index(self, iid):
        return self.get_children(self.parents[iid]).index(iid)

    def next(self, iid):
        sibs = self.get_children(self.parents[iid])
        return (sibs + [""])[sibs.index(iid) + 1]

    def move(self, iid, parent, n):
        sibs = [i for i in self.get_children(parent) if i != iid]
        self.order.remove(iid)
        self.order.insert(self.order.index(sibs[n]) if n < len(sibs) else len(self.order), iid)

    def selection(self):
        return self.sel

    def item(self, iid, option=None, **k):
        if "open" in k:
            self.opened[iid] = bool(k["open"])
        if "tags" in k:
            self.row_tags[iid] = tuple(k["tags"])
        if "image" in k:
            self.images[iid] = k["image"]
        if "values" in k:
            assert len(k["values"]) == len(self.cols)
            self.rows[iid] = dict(zip(self.cols, k["values"]))
        if option == "tags":
            return self.row_tags.get(iid, ())
        if option == "image":
            return self.images.get(iid, "")
        return self.opened.get(iid, False) if option == "open" else {"open": self.opened.get(iid, False)}

    def see(self, iid):
        self.seen = iid

    def yview(self, *a):
        return (getattr(self, "top", 0.0), 1.0)

    def yview_moveto(self, f):
        self.top = f

    def selection_set(self, *iids):
        """One row, several rows, or a list of rows - like Tk."""
        flat = []
        for i in iids:
            flat.extend(i if isinstance(i, (list, tuple)) else [i])
        self.sel = tuple(flat)

    def exists(self, iid):
        return iid in self.rows


class Menu(_W):
    """Records its entries; tests run one with .pick(label)."""
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.entries = []

    def add_command(self, label="", command=None, **k):
        self.entries.append((label, command))

    def add_cascade(self, label="", menu=None, **k):
        self.entries.append((label, menu))

    def add_separator(self, **k):
        self.entries.append(("-", None))

    def labels(self):
        return [lbl for lbl, _ in self.entries]

    def pick(self, label):
        return dict(self.entries)[label]()


def build_modules(save_path):
    """Return {module name: module} to drop into sys.modules."""
    tk = types.ModuleType("tkinter")
    for name in ("Tk", "Toplevel", "Frame", "Wm", "Label", "Text", "StringVar", "IntVar", "BooleanVar", "TclError", "PhotoImage",
                 "Canvas", "Menu", "Listbox"):
        setattr(tk, name, globals()[name])
    tk.DoubleVar = IntVar

    ttk = types.ModuleType("tkinter.ttk")
    for name in ("Frame", "Label", "Button", "Spinbox", "Checkbutton", "Entry", "Scrollbar", "Progressbar",
                 "LabelFrame", "PanedWindow", "Separator"):
        setattr(ttk, name, _W)
    ttk.Combobox, ttk.Style, ttk.Notebook, ttk.Treeview, ttk.STYLES = Combobox, Style, Notebook, Treeview, STYLES

    fd = types.ModuleType("tkinter.filedialog")
    fd.asksaveasfilename = lambda **k: save_path
    fd.askopenfilename = lambda **k: ""
    fd.askdirectory = lambda **k: ""

    mb = types.ModuleType("tkinter.messagebox")
    mb.shown = []
    mb.showerror = mb.showinfo = mb.showwarning = lambda *a, **k: mb.shown.append(a)
    mb.askyesno = mb.askyesnocancel = lambda *a, **k: True
    mb.answer = True  # what askokcancel answers (tests can change it)
    mb.askokcancel = lambda *a, **k: (mb.shown.append(a), mb.answer)[1]

    tk.ttk, tk.filedialog, tk.messagebox = ttk, fd, mb
    return {"tkinter": tk, "tkinter.ttk": ttk, "tkinter.filedialog": fd, "tkinter.messagebox": mb}
