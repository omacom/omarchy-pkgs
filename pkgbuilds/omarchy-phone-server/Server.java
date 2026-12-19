package org.omarchy.phone;

import android.accessibilityservice.AccessibilityServiceInfo;
import android.app.UiAutomation;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.graphics.Bitmap;
import android.graphics.Rect;
import android.net.LocalServerSocket;
import android.net.LocalSocket;
import android.os.Bundle;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;
import android.util.Base64;
import android.view.InputDevice;
import android.view.KeyCharacterMap;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

// Runs on the phone as the adb shell user through app_process, the way uiautomator does,
// and answers one JSON request per line on the abstract socket "omarchy-phone".
public final class Server {
  static final String SOCKET = "omarchy-phone";
  // Any app can reach an abstract socket; only adbd, which runs as shell (or root on a debug
  // build), may drive the phone through this one. Every local process on the computer can reach
  // adbd's forward, so a connection must also prove it holds the secret the client started this
  // server with, and the server proves the same back before the client sends anything.
  static final int SHELL_UID = 2000;
  // A connected UiAutomation turns accessibility on for every app, and some refuse to run beside
  // it, so the server leaves once nothing has asked anything for a while. The next command starts it again.
  static final long IDLE_MS = 10 * 60 * 1000;

  private final UiAutomation automation;
  private final String build;
  private final byte[] secret;
  private final Map<String, AccessibilityNodeInfo> nodes = new HashMap<>();
  // What the screen showing something else looks like, leaving out the click or focus an
  // action raises itself, which would otherwise pass for its result.
  private static final int SCREEN_CHANGES = android.view.accessibility.AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED
      | android.view.accessibility.AccessibilityEvent.TYPE_WINDOW_CONTENT_CHANGED
      | android.view.accessibility.AccessibilityEvent.TYPE_WINDOWS_CHANGED
      | android.view.accessibility.AccessibilityEvent.TYPE_VIEW_TEXT_CHANGED
      | android.view.accessibility.AccessibilityEvent.TYPE_VIEW_SCROLLED;
  private static final int WINDOW_SWAPS = android.view.accessibility.AccessibilityEvent.WINDOWS_CHANGE_ADDED
      | android.view.accessibility.AccessibilityEvent.WINDOWS_CHANGE_REMOVED
      | android.view.accessibility.AccessibilityEvent.WINDOWS_CHANGE_ACTIVE
      | android.view.accessibility.AccessibilityEvent.WINDOWS_CHANGE_FOCUSED;
  private volatile long events;
  private volatile long windowSwap;
  private volatile long lastEvent;
  private static volatile long lastRequest = SystemClock.uptimeMillis();

  // Counting accessibility events is how an action is known to have changed the screen, and the
  // screen to have settled since: neither shows in a tree read too soon.
  private Server(UiAutomation automation, String build, byte[] secret) {
    this.automation = automation;
    this.build = build;
    this.secret = secret;
    automation.setOnAccessibilityEventListener(event -> {
      try {
        observe(event);
      } catch (Throwable e) {
        // An event this Android cannot describe is no reason to stop serving.
      }
    });
  }

  private void observe(android.view.accessibility.AccessibilityEvent event) {
    {
      int type = event.getEventType();
      if ((type & SCREEN_CHANGES) != 0) {
        lastEvent = SystemClock.uptimeMillis();
        events++;
      }
      // A window coming or going says nothing more until the next activity has drawn, which can
      // be a quiet spell longer than any sensible wait for stillness.
      if (type == android.view.accessibility.AccessibilityEvent.TYPE_WINDOWS_CHANGED
          && (android.os.Build.VERSION.SDK_INT < 28 || (event.getWindowChanges() & WINDOW_SWAPS) != 0)) {
        windowSwap = lastEvent;
      } else if (type == android.view.accessibility.AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED) {
        windowSwap = 0;
      }
    }
  }

  public static void main(String[] args) throws Exception {
    if (Looper.getMainLooper() == null) {
      Looper.prepareMainLooper();
    }
    HandlerThread thread = new HandlerThread("omarchy-phone");
    thread.start();

    // The build the client started, so it can tell a server left by an older Omarchy and replace it,
    // and the secret, read from stdin rather than the command line every shell process can list.
    String secret = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8)).readLine();
    if (args.length < 1 || secret == null || secret.length() < 32) {
      System.out.println("usage: Server <build>, with the secret on stdin");
      System.exit(2);
    }
    Server server = new Server(connect(thread.getLooper()), args[0], secret.getBytes(StandardCharsets.UTF_8));
    // Made here, on the thread with a Looper, since an ActivityThread cannot be made without one.
    systemContext();
    LocalServerSocket listener = bind();
    System.out.println("listening");
    System.out.flush();

    Thread idle = new Thread(() -> {
      while (SystemClock.uptimeMillis() - lastRequest < IDLE_MS) {
        SystemClock.sleep(10_000);
      }
      System.exit(0);
    });
    idle.setDaemon(true);
    idle.start();

    java.util.concurrent.atomic.AtomicInteger open = new java.util.concurrent.atomic.AtomicInteger();
    while (true) {
      LocalSocket socket = listener.accept();
      // The client needs one connection at a time; a pile of them is someone else's.
      if (open.incrementAndGet() > 8) {
        open.decrementAndGet();
        socket.close();
        continue;
      }
      // Each connection on a thread of its own, so one that never proves itself holds nothing up;
      // requests themselves take turns in handle().
      new Thread(() -> {
        try (LocalSocket s = socket) {
          int uid = s.getPeerCredentials().getUid();
          if (uid == SHELL_UID || uid == 0) {
            s.setSoTimeout(2000);
            server.serve(s);
          }
        } catch (Throwable e) {
          // A client that went away mid-request is no reason to stop serving the next.
        } finally {
          open.decrementAndGet();
        }
      }).start();
    }
  }

  // A server being replaced can hold the name for a moment after it was told to stop.
  private static LocalServerSocket bind() throws Exception {
    for (int attempt = 0; ; attempt++) {
      try {
        return new LocalServerSocket(SOCKET);
      } catch (java.io.IOException e) {
        if (attempt >= 30) {
          throw e;
        }
        SystemClock.sleep(100);
      }
    }
  }

  // UiAutomation's shell constructor and connect(flags) are hidden. Keeping other
  // accessibility services running is what lets this sit beside TalkBack.
  private static UiAutomation connect(Looper looper) throws Exception {
    Class<?> connectionClass = Class.forName("android.app.UiAutomationConnection");
    Class<?> connectionInterface = Class.forName("android.app.IUiAutomationConnection");
    Object connection = connectionClass.getDeclaredConstructor().newInstance();
    Constructor<UiAutomation> constructor = UiAutomation.class.getDeclaredConstructor(Looper.class, connectionInterface);
    constructor.setAccessible(true);
    UiAutomation automation = constructor.newInstance(looper, connection);

    Method connect = UiAutomation.class.getDeclaredMethod("connect", int.class);
    connect.setAccessible(true);
    connect.invoke(automation, UiAutomation.FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES);

    AccessibilityServiceInfo info = automation.getServiceInfo();
    info.flags |= AccessibilityServiceInfo.FLAG_RETRIEVE_INTERACTIVE_WINDOWS
        | AccessibilityServiceInfo.FLAG_INCLUDE_NOT_IMPORTANT_VIEWS
        | AccessibilityServiceInfo.FLAG_REPORT_VIEW_IDS;
    automation.setServiceInfo(info);
    return automation;
  }

  // One request line, up to `max` bytes and, before the client has proved itself, a deadline:
  // dripping bytes or one endless line must not hold a connection open.
  private static String readLine(java.io.InputStream in, int max, long deadline) throws Exception {
    ByteArrayOutputStream line = new ByteArrayOutputStream();
    while (true) {
      int b = in.read();
      if (b < 0) {
        return line.size() == 0 ? null : line.toString("UTF-8");
      }
      if (b == '\n') {
        return line.toString("UTF-8");
      }
      line.write(b);
      if (line.size() > max || (deadline > 0 && SystemClock.uptimeMillis() > deadline)) {
        throw new java.io.IOException("request too long or too slow");
      }
    }
  }

  private void serve(LocalSocket socket) throws Exception {
    java.io.InputStream in = new java.io.BufferedInputStream(socket.getInputStream());
    OutputStream out = socket.getOutputStream();
    String line;
    String challenge = null;
    boolean trusted = false;
    long deadline = SystemClock.uptimeMillis() + 3000;
    while ((line = trusted ? readLine(in, 16 << 20, 0) : readLine(in, 4096, deadline)) != null) {
      if (trusted) {
        lastRequest = SystemClock.uptimeMillis();
      }
      JSONObject reply;
      try {
        JSONObject request = new JSONObject(line);
        String cmd = request.getString("cmd");
        if (cmd.equals("hello") && challenge == null) {
          challenge = Long.toHexString(new java.security.SecureRandom().nextLong()) + Long.toHexString(System.nanoTime());
          reply = new JSONObject().put("build", build).put("proof", proof("server", request.getString("nonce"))).put("nonce", challenge);
        } else if (cmd.equals("auth")) {
          trusted = challenge != null && java.security.MessageDigest.isEqual(
              proof("client", challenge).getBytes(StandardCharsets.UTF_8), request.getString("proof").getBytes(StandardCharsets.UTF_8));
          if (!trusted) {
            return;
          }
          socket.setSoTimeout(60_000);
          reply = new JSONObject();
        } else if (!trusted) {
          return;
        } else {
          synchronized (this) {
            reply = handle(request);
          }
        }
        reply.put("ok", true);
      } catch (Throwable e) {
        if (!trusted) {
          return;  // a stranger gets no second try
        }
        reply = new JSONObject();
        reply.put("ok", false);
        reply.put("error", e.getMessage() == null ? e.toString() : e.getMessage());
        // An argument the request should never have carried, or a control gone since it was listed,
        // as against the phone failing the request.
        reply.put("kind", e instanceof IllegalArgumentException ? "usage" : e instanceof Gone ? "gone" : "failed");
      }
      out.write((reply.toString() + "\n").getBytes(StandardCharsets.UTF_8));
      out.flush();
    }
  }

  private String proof(String side, String nonce) throws Exception {
    Mac mac = Mac.getInstance("HmacSHA256");
    mac.init(new SecretKeySpec(secret, "HmacSHA256"));
    byte[] digest = mac.doFinal((side + ":" + nonce).getBytes(StandardCharsets.UTF_8));
    StringBuilder hex = new StringBuilder();
    for (byte b : digest) {
      hex.append(String.format("%02x", b));
    }
    return hex.toString();
  }

  static final class Gone extends Exception {
    Gone(String message) {
      super(message);
    }
  }

  private JSONObject handle(JSONObject request) throws Exception {
    switch (request.getString("cmd")) {
      case "tree":
        return tree();
      case "act":
        return act(request);
      case "tap":
        return tap(request);
      case "swipe":
        return swipe(request);
      case "key":
        return key(request);
      case "text":
        return text(request.getString("text"));
      case "mark":
        return new JSONObject().put("mark", events);
      case "settle":
        return settle(request.getLong("since"), request.optLong("first", 800), request.optLong("quiet", 250), request.optLong("timeout", 2500));
      case "screenshot":
        return screenshot(request);
      case "info":
        return info();
      case "apps":
        return apps();
      default:
        throw new IllegalArgumentException("unknown command " + request.getString("cmd"));
    }
  }

  // Every window a person can act on, top first: a dialog or the keyboard, the app, the bars.
  private JSONObject tree() throws Exception {
    nodes.clear();
    JSONArray windows = new JSONArray();
    JSONArray list = new JSONArray();
    for (AccessibilityWindowInfo window : automation.getWindows()) {
      AccessibilityNodeInfo root = window.getRoot();
      if (root == null) {
        continue;
      }
      Rect bounds = new Rect();
      window.getBoundsInScreen(bounds);
      windows.put(new JSONObject()
          .put("id", window.getId())
          .put("type", windowType(window.getType()))
          .put("title", str(window.getTitle()))
          .put("package", str(root.getPackageName()))
          .put("active", window.isActive())
          .put("focused", window.isFocused())
          .put("layer", window.getLayer())
          .put("bounds", box(bounds)));
      walk(root, window.getId(), -1, list);
    }
    return display(new JSONObject().put("windows", windows).put("nodes", list));
  }

  // The default display's size as it is turned now, which is what touches are measured in.
  private static JSONObject display(JSONObject reply) throws Exception {
    Object displays = Class.forName("android.hardware.display.DisplayManagerGlobal").getMethod("getInstance").invoke(null);
    Object display = displays.getClass().getMethod("getDisplayInfo", int.class).invoke(displays, 0);
    return reply
        .put("width", display.getClass().getField("logicalWidth").getInt(display))
        .put("height", display.getClass().getField("logicalHeight").getInt(display))
        .put("rotation", display.getClass().getField("rotation").getInt(display));
  }

  private void walk(AccessibilityNodeInfo node, int window, int parent, JSONArray list) throws Exception {
    if (!node.isVisibleToUser()) {
      return;
    }
    String key = window + ":" + sourceId(node);
    nodes.put(key, node);
    Rect bounds = new Rect();
    node.getBoundsInScreen(bounds);

    JSONObject entry = new JSONObject()
        .put("key", key)
        .put("parent", parent)
        .put("class", str(node.getClassName()))
        .put("text", node.isPassword() ? "" : str(node.getText()))
        .put("desc", str(node.getContentDescription()))
        .put("id", str(node.getViewIdResourceName()))
        .put("bounds", box(bounds));
    if (android.os.Build.VERSION.SDK_INT >= 26) {
      entry.put("hint", str(node.getHintText()));
    }
    JSONArray flags = new JSONArray();
    if (node.isClickable()) flags.put("clickable");
    if (node.isLongClickable()) flags.put("longclickable");
    if (node.isEditable()) flags.put("editable");
    if (!node.isEnabled()) flags.put("disabled");
    if (node.isFocused()) flags.put("focused");
    if (node.isCheckable()) flags.put(node.isChecked() ? "checked" : "unchecked");
    if (node.isSelected()) flags.put("selected");
    if (node.isScrollable()) flags.put("scrollable");
    if (node.isPassword()) flags.put("password");
    if (node.isShowingHintText()) flags.put("hintshown");
    entry.put("flags", flags);

    int index = list.length();
    list.put(entry);
    for (int i = 0; i < node.getChildCount(); i++) {
      AccessibilityNodeInfo child = node.getChild(i);
      if (child != null) {
        walk(child, window, index, list);
      }
    }
  }

  private JSONObject act(JSONObject request) throws Exception {
    AccessibilityNodeInfo node = nodes.get(request.getString("key"));
    if (node == null || !node.refresh()) {
      throw new Gone("That control is no longer on screen. List the controls again.");
    }
    // The view must still be where it was listed: a recycled row rebinds the same view to other content.
    if (request.has("box")) {
      Rect bounds = new Rect();
      node.getBoundsInScreen(bounds);
      JSONArray box = request.getJSONArray("box");
      if (bounds.left != box.getInt(0) || bounds.top != box.getInt(1) || bounds.right != box.getInt(2) || bounds.bottom != box.getInt(3)) {
        throw new Gone("That control moved since it was listed. List the controls again.");
      }
    }
    if (request.has("says") && !request.getString("says").equals(says(node))) {
      throw new Gone("That control says something else now. List the controls again.");
    }
    if (!textIs(node, request)) {
      throw new Gone("That field says something else now. List the controls again.");
    }
    requireUnlocked();
    boolean done;
    switch (request.getString("action")) {
      case "click":
        done = node.performAction(AccessibilityNodeInfo.ACTION_CLICK);
        break;
      case "longclick":
        done = node.performAction(AccessibilityNodeInfo.ACTION_LONG_CLICK);
        break;
      case "settext": {
        if (node.isPassword()) {
          throw new IllegalStateException("that field takes a password");
        }
        Bundle arguments = new Bundle();
        arguments.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, request.getString("text"));
        done = node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, arguments);
        node.refresh();
        return new JSONObject().put("done", done).put("text", str(node.getText()));
      }
      case "imeenter":
        if (android.os.Build.VERSION.SDK_INT >= 30 && node.getActionList().contains(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER)) {
          done = node.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.getId());
        } else {
          // A key goes wherever focus is, which an app can have moved on from the field just filled.
          // Focused, never clicked: a click opens a dropdown or picker that Enter would then choose from.
          if (!holdsFocus(node, AccessibilityNodeInfo.ACTION_FOCUS) || !node.refresh() || !textIs(node, request)) {
            throw new IllegalStateException("Focus moved off the field after it was filled, so Enter was not pressed.");
          }
          sendKey(KeyEvent.KEYCODE_ENTER, 0, false);
          done = true;
        }
        break;
      case "scrollforward":
        done = node.performAction(AccessibilityNodeInfo.ACTION_SCROLL_FORWARD);
        break;
      case "scrollbackward":
        done = node.performAction(AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD);
        break;
      default:
        throw new IllegalArgumentException("unknown action " + request.getString("action"));
    }
    return new JSONObject().put("done", done);
  }

  // A field just filled is told apart by its text alone: an app can change its hint or description
  // once it holds text.
  private static boolean textIs(AccessibilityNodeInfo node, JSONObject request) throws Exception {
    return !request.has("textIs") || request.getString("textIs").equals(str(node.getText()));
  }

  // Focus moves a moment after it is asked for.
  private boolean holdsFocus(AccessibilityNodeInfo node, int action) {
    node.performAction(action);
    for (int i = 0; i < 24; i++) {
      AccessibilityNodeInfo focused = automation.findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
      if (focused != null && focused.equals(node)) {
        return true;
      }
      SystemClock.sleep(25);
    }
    return false;
  }

  // KEYCODE_WAKEUP does nothing to a phone that is awake, so taps never land on a dark screen.
  private void wake() {
    sendKey(KeyEvent.KEYCODE_WAKEUP, 0, true);
  }

  private JSONObject tap(JSONObject request) throws Exception {
    wake();
    requireUnlocked();
    float x = (float) request.getDouble("x");
    float y = (float) request.getDouble("y");
    long hold = request.optLong("hold", 0);
    long down = SystemClock.uptimeMillis();
    touch(down, down, MotionEvent.ACTION_DOWN, x, y);
    if (hold > 0) {
      SystemClock.sleep(hold);
    }
    touch(down, SystemClock.uptimeMillis(), MotionEvent.ACTION_UP, x, y);
    return new JSONObject();
  }

  private JSONObject swipe(JSONObject request) throws Exception {
    wake();
    requireUnlocked();
    float x1 = (float) request.getDouble("x1");
    float y1 = (float) request.getDouble("y1");
    float x2 = (float) request.getDouble("x2");
    float y2 = (float) request.getDouble("y2");
    long duration = Math.max(request.optLong("ms", 300), 10);
    long down = SystemClock.uptimeMillis();
    touch(down, down, MotionEvent.ACTION_DOWN, x1, y1);
    for (long t = 8; t < duration; t += 8) {
      float f = (float) t / duration;
      touch(down, down + t, MotionEvent.ACTION_MOVE, x1 + (x2 - x1) * f, y1 + (y2 - y1) * f);
      SystemClock.sleep(8);
    }
    touch(down, down + duration, MotionEvent.ACTION_MOVE, x2, y2);
    touch(down, down + duration, MotionEvent.ACTION_UP, x2, y2);
    return new JSONObject();
  }

  private void touch(long down, long time, int action, float x, float y) {
    MotionEvent event = MotionEvent.obtain(down, time, action, x, y, 0);
    event.setSource(InputDevice.SOURCE_TOUCHSCREEN);
    automation.injectInputEvent(event, true);
    event.recycle();
  }

  // Keys go asynchronously: waiting on Home or Back means waiting out the transition it starts.
  private JSONObject key(JSONObject request) throws Exception {
    int code = KeyEvent.keyCodeFromString("KEYCODE_" + request.getString("name"));
    if (code == KeyEvent.KEYCODE_UNKNOWN) {
      throw new IllegalArgumentException("no key named " + request.getString("name").toLowerCase());
    }
    if (request.optBoolean("check")) {
      return new JSONObject().put("code", code);
    }
    wake();
    requireUnlocked();
    sendKey(code, request.optInt("meta", 0), false);
    return new JSONObject().put("code", code);
  }

  private void sendKey(int code, int meta, boolean sync) {
    long now = SystemClock.uptimeMillis();
    for (int action : new int[] {KeyEvent.ACTION_DOWN, KeyEvent.ACTION_UP}) {
      KeyEvent event = new KeyEvent(now, now, action, code, 0, meta, KeyCharacterMap.VIRTUAL_KEYBOARD, 0, 0, InputDevice.SOURCE_KEYBOARD);
      automation.injectInputEvent(event, sync);
    }
  }

  // Typed into the focused field by setting its text, which takes any character and
  // needs no keyboard; a field that refuses that gets key presses for what a keyboard can type.
  private JSONObject text(String text) throws Exception {
    wake();
    requireUnlocked();
    AccessibilityNodeInfo field = automation.findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
    if (field == null || !field.isEditable()) {
      throw new IllegalStateException("No field has focus. Press the field first.");
    }
    if (field.isPassword()) {
      throw new IllegalStateException("The focused field takes a password. Ask the person to enter it.");
    }
    {
      CharSequence current = field.getText();
      String before = current == null || field.isShowingHintText() ? "" : current.toString();
      int start = field.getTextSelectionStart();
      int end = field.getTextSelectionEnd();
      if (start < 0 || end < 0 || start > before.length() || end > before.length()) {
        start = end = before.length();
      }
      String after = before.substring(0, Math.min(start, end)) + text + before.substring(Math.max(start, end));
      Bundle arguments = new Bundle();
      arguments.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, after);
      if (field.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, arguments)) {
        int caret = Math.min(start, end) + text.length();
        Bundle selection = new Bundle();
        selection.putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, caret);
        selection.putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, caret);
        field.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selection);
        return new JSONObject().put("via", "field");
      }
    }

    // Typed as keys only into the same field, still not a password: focus can move on its own,
    // as a one-time-code box does after each digit.
    AccessibilityNodeInfo now = automation.findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
    if (now == null || !now.equals(field) || now.isPassword()) {
      throw new IllegalStateException("The field lost focus before it could be typed into. Press it again.");
    }
    KeyEvent[] events = KeyCharacterMap.load(KeyCharacterMap.VIRTUAL_KEYBOARD).getEvents(text.toCharArray());
    if (events == null) {
      throw new IllegalStateException("The field would not take the text, and a keyboard cannot type it");
    }
    for (KeyEvent event : events) {
      automation.injectInputEvent(event, true);
    }
    return new JSONObject().put("via", "keys");
  }

  // Between one activity and the next no app window shows at all.
  private boolean appShowing() {
    for (AccessibilityWindowInfo window : automation.getWindows()) {
      if (window.getType() == AccessibilityWindowInfo.TYPE_APPLICATION) {
        return true;
      }
    }
    return false;
  }

  // Waits up to `first` ms for the screen to start changing after mark `since`, then until it has
  // been still for `quiet` ms, all within `timeout`.
  private JSONObject settle(long since, long first, long quiet, long timeout) throws Exception {
    long start = SystemClock.uptimeMillis();
    while (events <= since && SystemClock.uptimeMillis() - start < first) {
      SystemClock.sleep(15);
    }
    boolean changed = events > since;
    boolean settled = !changed;
    while (changed && SystemClock.uptimeMillis() - start < timeout) {
      long now = SystemClock.uptimeMillis();
      boolean drawing = windowSwap > 0 && (now - windowSwap < 800 || !appShowing());
      if (!drawing && now - lastEvent >= quiet) {
        settled = true;
        break;
      }
      SystemClock.sleep(15);
    }
    return new JSONObject().put("changed", changed).put("settled", settled);
  }

  private JSONObject screenshot(JSONObject request) throws Exception {
    Bitmap shot = automation.takeScreenshot();
    if (shot == null) {
      throw new IllegalStateException("the phone gave no screenshot");
    }
    int width = shot.getWidth();
    int height = shot.getHeight();
    double scale = request.optDouble("scale", 1.0);
    if (scale > 0 && scale < 1.0) {
      Bitmap scaled = Bitmap.createScaledBitmap(shot, Math.max(1, (int) (width * scale)), Math.max(1, (int) (height * scale)), true);
      shot.recycle();
      shot = scaled;
    }
    boolean jpeg = "jpeg".equals(request.optString("format", "png"));
    ByteArrayOutputStream bytes = new ByteArrayOutputStream();
    shot.compress(jpeg ? Bitmap.CompressFormat.JPEG : Bitmap.CompressFormat.PNG, request.optInt("quality", 80), bytes);
    JSONObject reply = new JSONObject()
        .put("width", shot.getWidth())
        .put("height", shot.getHeight())
        .put("screenWidth", width)
        .put("screenHeight", height)
        .put("data", Base64.encodeToString(bytes.toByteArray(), Base64.NO_WRAP));
    shot.recycle();
    return reply;
  }

  // Checked again just before input, since the phone can lock between one command and the next.
  private void requireUnlocked() throws Exception {
    Object window = service("window", "android.view.IWindowManager");
    boolean locked = window == null || (Boolean) window.getClass().getMethod("isKeyguardLocked").invoke(window);
    if (locked && keyguardSecure(window)) {
      throw new IllegalStateException("The phone is locked. Ask the person to unlock it; its PIN is theirs to enter.");
    }
  }

  private static boolean keyguardSecure(Object window) {
    try {
      return (Boolean) window.getClass().getMethod("isKeyguardSecure", int.class).invoke(window, 0);
    } catch (Exception e) {
      return true;
    }
  }

  private JSONObject info() throws Exception {
    JSONObject reply = new JSONObject()
        .put("model", android.os.Build.MODEL)
        .put("sdk", android.os.Build.VERSION.SDK_INT)
        .put("release", android.os.Build.VERSION.RELEASE);
    display(reply);
    Object power = service("power", "android.os.IPowerManager");
    if (power != null) {
      reply.put("awake", (Boolean) power.getClass().getMethod("isInteractive").invoke(power));
    }
    Object window = service("window", "android.view.IWindowManager");
    if (window != null) {
      reply.put("locked", (Boolean) window.getClass().getMethod("isKeyguardLocked").invoke(window));
      reply.put("secure", keyguardSecure(window));
    }
    return reply;
  }

  // Every app with a launcher icon, by the name under that icon.
  private JSONObject apps() throws Exception {
    PackageManager packages = systemContext().getPackageManager();
    Intent launcher = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER);
    JSONArray list = new JSONArray();
    for (ResolveInfo app : packages.queryIntentActivities(launcher, 0)) {
      list.put(new JSONObject()
          .put("name", str(app.loadLabel(packages)))
          .put("package", app.activityInfo.packageName)
          .put("activity", app.activityInfo.name));
    }
    return new JSONObject().put("apps", list);
  }

  private static Context context;

  // app_process has no Context, so make the one an ActivityThread hands the system,
  // as scrcpy does, which is enough to read app names.
  private static Context systemContext() throws Exception {
    if (context == null) {
      Class<?> threadClass = Class.forName("android.app.ActivityThread");
      Constructor<?> constructor = threadClass.getDeclaredConstructor();
      constructor.setAccessible(true);
      Object thread = constructor.newInstance();
      Field current = threadClass.getDeclaredField("sCurrentActivityThread");
      current.setAccessible(true);
      current.set(null, thread);
      Method getSystemContext = threadClass.getDeclaredMethod("getSystemContext");
      getSystemContext.setAccessible(true);
      context = (Context) getSystemContext.invoke(thread);
    }
    return context;
  }

  private static Object service(String name, String interfaceName) {
    try {
      Method getService = Class.forName("android.os.ServiceManager").getMethod("getService", String.class);
      IBinder binder = (IBinder) getService.invoke(null, name);
      Class<?> stub = Class.forName(interfaceName + "$Stub");
      return stub.getMethod("asInterface", IBinder.class).invoke(null, binder);
    } catch (Exception e) {
      return null;
    }
  }

  // A node's source id stays the same for as long as its view exists, which is what
  // lets a control keep its number between listings.
  private static long sourceId(AccessibilityNodeInfo node) {
    try {
      return (Long) AccessibilityNodeInfo.class.getMethod("getSourceNodeId").invoke(node);
    } catch (Exception e) {
      return node.hashCode();
    }
  }

  private static String windowType(int type) {
    switch (type) {
      case AccessibilityWindowInfo.TYPE_APPLICATION: return "app";
      case AccessibilityWindowInfo.TYPE_INPUT_METHOD: return "keyboard";
      case AccessibilityWindowInfo.TYPE_SYSTEM: return "system";
      case AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY: return "overlay";
      case AccessibilityWindowInfo.TYPE_SPLIT_SCREEN_DIVIDER: return "divider";
      default: return "other";
    }
  }

  // What a node shows, for telling the view listed from the same view rebound to other content.
  static String says(AccessibilityNodeInfo node) {
    String hint = android.os.Build.VERSION.SDK_INT >= 26 ? str(node.getHintText()) : "";
    return (node.isPassword() ? "" : str(node.getText())) + "\u001f" + str(node.getContentDescription()) + "\u001f" + hint;
  }

  private static JSONArray box(Rect r) {
    return new JSONArray().put(r.left).put(r.top).put(r.right).put(r.bottom);
  }

  private static String str(CharSequence s) {
    return s == null ? "" : s.toString();
  }
}
