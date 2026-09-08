"use strict";

/* The smallest DOM that catchfree/web/assets/*.js actually needs.
 *
 * The web layer is stdlib-only by the same rule the Python is: no npm, no
 * jsdom, no build step. So this file is the document object model, hand-cut to
 * the exact surface app.js touches and nothing more -- a node or a property
 * nothing in catchfree/web/assets uses is not here, deliberately. It is a TEST
 * DOUBLE for a browser, and only for a browser: where it and a real Chromium
 * ever disagree, Chromium is right and this is the bug. Nothing in this
 * directory stands in for bridge.py any more -- that is what deleting the
 * fixture bought, and tests/js/server.test.js is what keeps it true.
 *
 * Three things live here:
 *   - a tiny HTML parser, so the tests run against the REAL index.html rather
 *     than against a hand-built tree that could drift away from the markup
 *     actually shipped;
 *   - the node/element/event model app.js drives;
 *   - a FAKE CLOCK. setInterval is how the stats poll and the uptime clock
 *     work, and a test that has to wait a real second per tick is a test
 *     nobody runs. clock.tick(ms) advances time by hand instead.
 */

// -- html ---------------------------------------------------------------

// Only the ones index.html actually uses; an unknown void element would just
// nest wrongly rather than fail loudly, so the list stays explicit.
var VOID_TAGS = { area: 1, base: 1, br: 1, col: 1, hr: 1, img: 1, input: 1,
                  link: 1, meta: 1, param: 1, source: 1, track: 1, wbr: 1 };

var NAMED_ENTITIES = { amp: "&", lt: "<", gt: ">", quot: "\"", apos: "'", nbsp: " " };

function decodeEntities(text) {
  return text.replace(/&(#x?[0-9a-fA-F]+|[a-zA-Z]+);/g, function (whole, body) {
    if (body.charAt(0) === "#") {
      var digits = body.charAt(1) === "x" || body.charAt(1) === "X"
        ? parseInt(body.slice(2), 16)
        : parseInt(body.slice(1), 10);
      return isNaN(digits) ? whole : String.fromCharCode(digits);
    }
    var named = NAMED_ENTITIES[body.toLowerCase()];
    return named === undefined ? whole : named;
  });
}

function parseAttributes(source) {
  var attrs = {};
  var re = /([:@\w-]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'>]+))?/g;
  var match;
  while ((match = re.exec(source)) !== null) {
    var value = match[2] === undefined ? "" : match[2];
    if (value.charAt(0) === "\"" || value.charAt(0) === "'") { value = value.slice(1, -1); }
    attrs[match[1].toLowerCase()] = decodeEntities(value);
  }
  return attrs;
}

/* Enough of an HTML parser for our own markup: elements, attributes, void
 * elements, comments, the doctype, and text with entities. It is not a
 * tolerant parser -- it assumes the file is well formed, which ours is and
 * which the "no innerHTML anywhere" rule keeps true. */
function parseFragment(html, doc) {
  var root = doc.createElement("#root");
  var stack = [root];
  var i = 0;
  while (i < html.length) {
    var lt = html.indexOf("<", i);
    if (lt === -1) { lt = html.length; }
    if (lt > i) {
      var text = html.slice(i, lt);
      if (text.trim()) {
        stack[stack.length - 1].appendChild(doc.createTextNode(decodeEntities(text)));
      }
    }
    if (lt >= html.length) { break; }
    if (html.substr(lt, 4) === "<!--") {
      var endComment = html.indexOf("-->", lt);
      i = endComment === -1 ? html.length : endComment + 3;
      continue;
    }
    var gt = html.indexOf(">", lt);
    if (gt === -1) { break; }
    var tag = html.slice(lt + 1, gt).trim();
    i = gt + 1;
    if (tag.charAt(0) === "!" || tag.charAt(0) === "?") { continue; }   // doctype
    if (tag.charAt(0) === "/") {
      var closing = tag.slice(1).trim().toLowerCase();
      for (var s = stack.length - 1; s > 0; s--) {
        if (stack[s].localName === closing) { stack.length = s; break; }
      }
      continue;
    }
    var selfClosing = tag.charAt(tag.length - 1) === "/";
    if (selfClosing) { tag = tag.slice(0, -1); }
    var space = tag.search(/\s/);
    var name = (space === -1 ? tag : tag.slice(0, space)).toLowerCase();
    var element = doc.createElement(name);
    var attrs = parseAttributes(space === -1 ? "" : tag.slice(space));
    for (var key in attrs) {
      if (Object.prototype.hasOwnProperty.call(attrs, key)) { element.setAttribute(key, attrs[key]); }
    }
    stack[stack.length - 1].appendChild(element);
    if (!selfClosing && !VOID_TAGS[name]) { stack.push(element); }
  }
  return root;
}

// -- selectors ----------------------------------------------------------

/* tag / #id / .class / [attr] / [attr="value"], joined by descendant
 * combinators. That is every selector app.js uses; anything richer throws
 * rather than quietly matching nothing. */
function parseCompound(src) {
  var comp = { tag: null, id: null, classes: [], attrs: [] };
  var i = 0;
  while (i < src.length) {
    var ch = src.charAt(i);
    var rest = src.slice(i + 1);
    var word;
    if (ch === "#") {
      word = /^[\w-]+/.exec(rest);
      comp.id = word[0];
      i += 1 + word[0].length;
    } else if (ch === ".") {
      word = /^[\w-]+/.exec(rest);
      comp.classes.push(word[0]);
      i += 1 + word[0].length;
    } else if (ch === "[") {
      var end = src.indexOf("]", i);
      if (end === -1) { throw new Error("unsupported selector: " + src); }
      var body = src.slice(i + 1, end);
      var eq = body.indexOf("=");
      if (eq === -1) {
        comp.attrs.push([body.trim().toLowerCase(), null]);
      } else {
        comp.attrs.push([body.slice(0, eq).trim().toLowerCase(),
                         body.slice(eq + 1).trim().replace(/^["']|["']$/g, "")]);
      }
      i = end + 1;
    } else {
      word = /^[\w-]+/.exec(src.slice(i));
      if (!word) { throw new Error("unsupported selector: " + src); }
      comp.tag = word[0].toUpperCase();
      i += word[0].length;
    }
  }
  return comp;
}

function parseSelector(selector) {
  return String(selector).trim().split(/\s+/).map(parseCompound);
}

function matchesCompound(element, comp) {
  if (element.nodeType !== 1) { return false; }
  if (comp.tag && element.tagName !== comp.tag) { return false; }
  if (comp.id && element.getAttribute("id") !== comp.id) { return false; }
  for (var c = 0; c < comp.classes.length; c++) {
    if (!element.classList.contains(comp.classes[c])) { return false; }
  }
  for (var a = 0; a < comp.attrs.length; a++) {
    var got = element.getAttribute(comp.attrs[a][0]);
    if (got === null) { return false; }
    if (comp.attrs[a][1] !== null && got !== comp.attrs[a][1]) { return false; }
  }
  return true;
}

function matchesSelector(element, compounds) {
  if (!matchesCompound(element, compounds[compounds.length - 1])) { return false; }
  var at = compounds.length - 2;
  var parent = element.parentNode;
  while (at >= 0 && parent) {
    if (matchesCompound(parent, compounds[at])) { at--; }
    parent = parent.parentNode;
  }
  return at < 0;
}

function descendants(root, out) {
  for (var i = 0; i < root.childNodes.length; i++) {
    var child = root.childNodes[i];
    if (child.nodeType !== 1) { continue; }
    out.push(child);
    descendants(child, out);
  }
  return out;
}

// -- nodes ---------------------------------------------------------------

function TextNode(text) {
  this.nodeType = 3;
  this.childNodes = [];
  this.parentNode = null;
  this.data = String(text);
}

Object.defineProperty(TextNode.prototype, "textContent", {
  get: function () { return this.data; },
  set: function (value) { this.data = String(value); }
});

function Fragment() {
  this.nodeType = 11;
  this.childNodes = [];
  this.parentNode = null;
}

Fragment.prototype.appendChild = function (child) {
  return Element.prototype.appendChild.call(this, child);
};

Fragment.prototype.removeChild = function (child) {
  return Element.prototype.removeChild.call(this, child);
};

function makeDataset(element) {
  function attrName(name) {
    return "data-" + String(name).replace(/[A-Z]/g, function (c) { return "-" + c.toLowerCase(); });
  }
  return new Proxy({}, {
    get: function (_target, name) {
      if (typeof name !== "string") { return undefined; }
      var got = element.getAttribute(attrName(name));
      return got === null ? undefined : got;
    },
    set: function (_target, name, value) {
      element.setAttribute(attrName(name), String(value));
      return true;
    },
    has: function (_target, name) {
      return typeof name === "string" && element.getAttribute(attrName(name)) !== null;
    },
    deleteProperty: function (_target, name) {
      element.removeAttribute(attrName(name));
      return true;
    }
  });
}

function makeClassList(element) {
  function read() {
    var raw = element.getAttribute("class") || "";
    return raw.split(/\s+/).filter(Boolean);
  }
  function write(list) { element.setAttribute("class", list.join(" ")); }
  return {
    contains: function (name) { return read().indexOf(name) !== -1; },
    add: function (name) { var l = read(); if (l.indexOf(name) === -1) { l.push(name); write(l); } },
    remove: function (name) { write(read().filter(function (n) { return n !== name; })); },
    toggle: function (name, force) {
      var on = force === undefined ? !this.contains(name) : Boolean(force);
      if (on) { this.add(name); } else { this.remove(name); }
      return on;
    }
  };
}

/* Attributes that a page reads and writes as PROPERTIES, mapped onto the
 * attribute of the same name so the parsed markup and the code agree: string
 * ones on the left, boolean ones (present/absent) on the right. */
var STRING_PROPS = ["id", "title", "value", "type", "name", "placeholder", "href", "src",
                    "returnValue"];
var BOOL_PROPS = ["hidden", "disabled", "open", "checked", "required"];

function Element(tag) {
  this.nodeType = 1;
  this.localName = String(tag).toLowerCase();
  this.tagName = this.localName.toUpperCase();
  this.childNodes = [];
  this.parentNode = null;
  this.ownerDocument = null;
  this._attributes = {};
  this._listeners = {};
  this.dataset = makeDataset(this);
  this.classList = makeClassList(this);
  // Geometry: every element is a zero-sized box unless a test says otherwise.
  // renderLogs()'s "am I at the tail" arithmetic works out to "yes" on zeros,
  // which is the behaviour worth exercising by default.
  this.scrollTop = 0;
  this.scrollHeight = 0;
  this.clientHeight = 0;
  this.clientWidth = 0;
  this._rect = { width: 0, height: 0, top: 0, left: 0 };
}

Element.prototype.setAttribute = function (name, value) {
  this._attributes[String(name).toLowerCase()] = String(value);
};

Element.prototype.getAttribute = function (name) {
  var key = String(name).toLowerCase();
  return Object.prototype.hasOwnProperty.call(this._attributes, key) ? this._attributes[key] : null;
};

Element.prototype.removeAttribute = function (name) {
  delete this._attributes[String(name).toLowerCase()];
};

Element.prototype.hasAttribute = function (name) {
  return this.getAttribute(name) !== null;
};

Element.prototype.appendChild = function (child) {
  if (child.nodeType === 11) {
    var moving = child.childNodes.slice();
    child.childNodes.length = 0;
    for (var i = 0; i < moving.length; i++) {
      moving[i].parentNode = null;          // already detached, above
      this.appendChild(moving[i]);
    }
    return child;
  }
  if (child.parentNode) { child.parentNode.removeChild(child); }
  child.parentNode = this;
  this.childNodes.push(child);
  /* A <script src> appended to the document is FETCHED AND RUN by the
   * browser, and then fires "load" on the element. app.js loads its browser
   * fixture that way (see fixtureRequested()/loadFixture()), so the shim has
   * to do the same or that path is untestable. Asynchronously, via
   * setImmediate, because being async is the property the real thing has --
   * a shim that ran the script synchronously would hide an ordering bug
   * rather than catch one. Only when the document has a loadScript: a
   * document that was given none simply does not run scripts, which is what
   * every other test here wants. */
  if (child.nodeType === 1 && child.localName === "script" && child.getAttribute("src")
      && child.ownerDocument && typeof child.ownerDocument.loadScript === "function") {
    setImmediate(function () {
      var failed = false;
      try {
        child.ownerDocument.loadScript(child);
      } catch (err) {
        failed = true;
      }
      child.dispatchEvent(new DomEvent(failed ? "error" : "load",
                                       { bubbles: false, target: child }));
    });
  }
  return child;
};

Element.prototype.removeChild = function (child) {
  var at = this.childNodes.indexOf(child);
  if (at !== -1) { this.childNodes.splice(at, 1); child.parentNode = null; }
  return child;
};

Element.prototype.querySelector = function (selector) {
  var all = this.querySelectorAll(selector);
  return all.length ? all[0] : null;
};

Element.prototype.querySelectorAll = function (selector) {
  var compounds = parseSelector(selector);
  return descendants(this, []).filter(function (element) {
    return matchesSelector(element, compounds);
  });
};

Element.prototype.matches = function (selector) {
  return matchesSelector(this, parseSelector(selector));
};

Element.prototype.closest = function (selector) {
  var compounds = parseSelector(selector);
  var at = this;
  while (at && at.nodeType === 1) {
    if (matchesSelector(at, compounds)) { return at; }
    at = at.parentNode;
  }
  return null;
};

Element.prototype.getBoundingClientRect = function () { return this._rect; };

Element.prototype.scrollIntoView = function () { this._scrolledIntoView = true; };

Element.prototype.focus = function () {
  if (this.ownerDocument) { this.ownerDocument.activeElement = this; }
};

Element.prototype.blur = function () {
  if (this.ownerDocument && this.ownerDocument.activeElement === this) {
    this.ownerDocument.activeElement = this.ownerDocument.body;
  }
};

Element.prototype.addEventListener = function (type, fn, options) {
  (this._listeners[type] = this._listeners[type] || []).push({
    fn: fn, once: Boolean(options && options.once)
  });
};

Element.prototype.removeEventListener = function (type, fn) {
  var list = this._listeners[type];
  if (!list) { return; }
  this._listeners[type] = list.filter(function (entry) { return entry.fn !== fn; });
};

/* Bubbling is the point: every card and fleet control in app.js is reached
 * through ONE delegated listener on an ancestor, so a dispatch that did not
 * walk up the tree would exercise none of them. */
Element.prototype.dispatchEvent = function (event) {
  event.target = event.target || this;
  var path = [];
  var at = this;
  while (at) { path.push(at); at = at.parentNode; }
  if (this.ownerDocument) {
    path.push(this.ownerDocument);
    if (this.ownerDocument.defaultView) { path.push(this.ownerDocument.defaultView); }
  }
  for (var i = 0; i < path.length; i++) {
    fire(path[i], event);
    if (event.bubbles === false || event.cancelBubble) { break; }
  }
  return !event.defaultPrevented;
};

Element.prototype.click = function () {
  this.dispatchEvent(new DomEvent("click", { bubbles: true, target: this }));
};

Object.defineProperty(Element.prototype, "className", {
  get: function () { return this.getAttribute("class") || ""; },
  set: function (value) { this.setAttribute("class", value); }
});

Object.defineProperty(Element.prototype, "textContent", {
  get: function () {
    var out = "";
    for (var i = 0; i < this.childNodes.length; i++) { out += this.childNodes[i].textContent; }
    return out;
  },
  set: function (value) {
    for (var i = 0; i < this.childNodes.length; i++) { this.childNodes[i].parentNode = null; }
    this.childNodes.length = 0;
    if (value !== "" && value !== null && value !== undefined) {
      this.appendChild(new TextNode(value));
    }
  }
});

Object.defineProperty(Element.prototype, "children", {
  get: function () {
    return this.childNodes.filter(function (n) { return n.nodeType === 1; });
  }
});

Object.defineProperty(Element.prototype, "isContentEditable", { get: function () { return false; } });

/* form.elements, rebuilt on every read: a plain name -> element map, which is
 * the only shape app.js uses it in (form.elements.account, form.elements[name]). */
Object.defineProperty(Element.prototype, "elements", {
  get: function () {
    var out = {};
    descendants(this, []).forEach(function (element) {
      var name = element.getAttribute("name");
      if (name && !Object.prototype.hasOwnProperty.call(out, name)) { out[name] = element; }
    });
    return out;
  }
});

STRING_PROPS.forEach(function (prop) {
  Object.defineProperty(Element.prototype, prop, {
    get: function () { return this.getAttribute(prop) || ""; },
    set: function (value) { this.setAttribute(prop, value === null ? "" : String(value)); }
  });
});

BOOL_PROPS.forEach(function (prop) {
  Object.defineProperty(Element.prototype, prop, {
    get: function () { return this.hasAttribute(prop); },
    set: function (value) {
      if (value) { this.setAttribute(prop, ""); } else { this.removeAttribute(prop); }
    }
  });
});

Element.prototype.showModal = function () { this.open = true; };

Element.prototype.close = function (value) {
  if (value !== undefined) { this.returnValue = value; }
  this.open = false;
  this.dispatchEvent(new DomEvent("close", { bubbles: false, target: this }));
};

/* A canvas that records instead of drawing. The sparklines are geometry over
 * a sample buffer, and the thing worth asserting is that the geometry ran at
 * all with the numbers it was given -- not what the pixels look like. */
function makeCanvas(element) {
  var ops = [];
  var context = {
    ops: ops,
    lineWidth: 0,
    strokeStyle: "",
    setTransform: function () { ops.push(["setTransform"].concat([].slice.call(arguments))); },
    clearRect: function () { ops.push(["clearRect"].concat([].slice.call(arguments))); },
    beginPath: function () { ops.push(["beginPath"]); },
    moveTo: function (x, y) { ops.push(["moveTo", x, y]); },
    lineTo: function (x, y) { ops.push(["lineTo", x, y]); },
    stroke: function () { ops.push(["stroke"]); }
  };
  element.width = 0;
  element.height = 0;
  element._rect = { width: 220, height: 36, top: 0, left: 0 };
  element.getContext = function () { return context; };
  return element;
}

// -- events --------------------------------------------------------------

function DomEvent(type, init) {
  init = init || {};
  this.type = type;
  this.bubbles = init.bubbles !== false;
  this.target = init.target || null;
  this.defaultPrevented = false;
  this.cancelBubble = false;
  for (var key in init) {
    if (key !== "bubbles" && key !== "target"
        && Object.prototype.hasOwnProperty.call(init, key)) {
      this[key] = init[key];
    }
  }
}

DomEvent.prototype.preventDefault = function () { this.defaultPrevented = true; };
DomEvent.prototype.stopPropagation = function () { this.cancelBubble = true; };

function fire(target, event) {
  var list = target._listeners && target._listeners[event.type];
  if (!list || !list.length) { return; }
  var copy = list.slice();
  for (var i = 0; i < copy.length; i++) {
    if (copy[i].once) { target.removeEventListener(event.type, copy[i].fn); }
    copy[i].fn.call(target, event);
  }
}

// -- the clock ------------------------------------------------------------

/* setInterval/setTimeout, under the test's control. The stats poll is a 1 Hz
 * interval and the uptime clock another; a test that waited on the real ones
 * would take minutes and still be flaky. */
function Clock() {
  this.now = 0;
  this._next = 1;
  this._timers = new Map();
}

Clock.prototype.setTimeout = function (fn, delay) {
  var id = this._next++;
  this._timers.set(id, { fn: fn, at: this.now + (delay || 0), every: null });
  return id;
};

Clock.prototype.setInterval = function (fn, delay) {
  var id = this._next++;
  var every = delay || 1;
  this._timers.set(id, { fn: fn, at: this.now + every, every: every });
  return id;
};

Clock.prototype.clear = function (id) { this._timers.delete(id); };

/* Lets every microtask queued so far run, which is what an engine does
 * between two timer callbacks: setImmediate is a macrotask, so anything a
 * callback promised has settled by the time this resolves. */
function drainMicrotasks() {
  return new Promise(function (resolve) { setImmediate(resolve); })
    .then(function () { return new Promise(function (resolve) { setImmediate(resolve); }); });
}

/* Advances time, firing whatever comes due in order. Intervals re-arm, so a
 * 5000 ms tick over a 1 Hz poll fires it five times -- which is exactly the
 * shape of the "one request per tick, unbounded" bug this exists to catch.
 *
 * ASYNC, and it has to be: promises settle between real timer callbacks, so a
 * tick loop that fired five callbacks without letting any of them resolve in
 * between would make every in-flight guard look like it was working. Await it.
 */
Clock.prototype.tick = async function (ms) {
  var until = this.now + ms;
  for (;;) {
    var due = null;
    var dueId = null;
    this._timers.forEach(function (timer, id) {
      if (timer.at <= until && (due === null || timer.at < due.at)) { due = timer; dueId = id; }
    });
    if (due === null) { break; }
    this.now = due.at;
    if (due.every) { due.at = this.now + due.every; } else { this._timers.delete(dueId); }
    due.fn();
    await drainMicrotasks();
  }
  this.now = until;
  await drainMicrotasks();
};

Object.defineProperty(Clock.prototype, "pending", {
  get: function () { return this._timers.size; }
});

// -- the document ---------------------------------------------------------

function Document() {
  this.nodeType = 9;
  this._listeners = {};
  this.childNodes = [];
  this.parentNode = null;
  this.defaultView = null;
  this.activeElement = null;
}

Document.prototype.createElement = function (tag) {
  var element = new Element(tag);
  element.ownerDocument = this;
  if (element.localName === "canvas") { makeCanvas(element); }
  return element;
};

Document.prototype.createTextNode = function (text) { return new TextNode(text); };
Document.prototype.createDocumentFragment = function () { return new Fragment(); };

Document.prototype.getElementById = function (id) {
  var found = null;
  descendants(this.documentElement, []).some(function (element) {
    if (element.getAttribute("id") === id) { found = element; return true; }
    return false;
  });
  return found;
};

Document.prototype.querySelector = function (selector) {
  return Element.prototype.querySelector.call(this.documentElement, selector);
};

Document.prototype.querySelectorAll = function (selector) {
  return Element.prototype.querySelectorAll.call(this.documentElement, selector);
};

Document.prototype.addEventListener = Element.prototype.addEventListener;
Document.prototype.removeEventListener = Element.prototype.removeEventListener;
Document.prototype.dispatchEvent = function (event) {
  event.target = event.target || this;
  fire(this, event);
  if (this.defaultView && event.bubbles !== false) { fire(this.defaultView, event); }
  return !event.defaultPrevented;
};

/* Parses `html` into a document and hands back the document plus the window
 * object it belongs to. The window IS the sandbox global (see harness.js):
 * app.js only ever reaches the outside world through window.*, so making the
 * two the same object is what lets a vm context stand in for a page. */
function makeDocument(html) {
  var doc = new Document();
  var root = parseFragment(html, doc);
  var htmlElement = root.querySelector("html") || root;
  doc.documentElement = htmlElement;
  htmlElement.parentNode = null;
  doc.childNodes = [htmlElement];
  doc.body = doc.querySelector("body") || htmlElement;
  doc.head = doc.querySelector("head") || htmlElement;
  doc.activeElement = doc.body;
  // Every element the parser built predates ownerDocument being handed out
  // in createElement only for nodes made later; give the parsed ones theirs.
  descendants(htmlElement, []).forEach(function (element) { element.ownerDocument = doc; });
  htmlElement.ownerDocument = doc;
  return doc;
}

module.exports = {
  Clock: Clock,
  Document: Document,
  DomEvent: DomEvent,
  Element: Element,
  Fragment: Fragment,
  TextNode: TextNode,
  decodeEntities: decodeEntities,
  descendants: descendants,
  makeDocument: makeDocument,
  parseFragment: parseFragment
};
