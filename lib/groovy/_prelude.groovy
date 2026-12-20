// mc-ai-e2e prelude, prepended to every script in this directory before it goes to mc_execute.
// `P` (a map of the command's parameters) is defined above this text by mc-ai-e2e.
// Rules of the environment: Minecraft classes only through java.type(...); keep game-object
// access inside sync { } (one hop to the client thread instead of one per field); return J(x),
// a compact JSON string, so mc-ai-e2e can parse the result without the bridge's typed tree.
def BI = java.type('net.minecraft.core.registries.BuiltInRegistries')
def DC = java.type('net.minecraft.core.component.DataComponents')
def CS = java.type('net.minecraft.network.chat.ComponentSerialization')
def JsonOps = java.type('com.mojang.serialization.JsonOps')
def ItemStack = java.type('net.minecraft.world.item.ItemStack')

def J
J = { v ->
  if (v == null) return 'null'
  if (v instanceof Boolean) return v.toString()
  if (v instanceof Number) return (v instanceof Double || v instanceof Float) && (v.isNaN() || v.isInfinite()) ? 'null' : v.toString()
  if (v instanceof Map) return '{' + v.collect { k, x -> J(k.toString()) + ':' + J(x) }.join(',') + '}'
  if (v instanceof Collection || v instanceof Object[]) return '[' + v.collect { J(it) }.join(',') + ']'
  def s = v.toString(), b = new StringBuilder('"')
  for (ch in s.toCharArray()) {
    if (ch == '"' as char) b.append('\\"')
    else if (ch == '\\' as char) b.append('\\\\')
    else if ((ch as int) < 0x20) b.append(String.format('\\u%04x', ch as int))
    else b.append(ch)
  }
  b.append('"').toString()
}
def ops = { level.registryAccess().createSerializationContext(JsonOps.INSTANCE) }
def plain = { c -> c == null ? null : c.getString() }
def compJson = { c -> c == null ? null : CS.CODEC.encodeStart(ops(), c).getOrThrow().toString() }
def shortName = { o -> def n = java.typeName(o); n.substring(n.lastIndexOf('.') + 1) }
def itemInfo = { st, boolean full = false ->
  if (st == null || st.isEmpty()) return null
  def m = [id: BI.ITEM.getKey(st.getItem()).toString(), count: st.getCount()]
  def custom = st.get(DC.CUSTOM_NAME)
  def hover = st.getHoverName()
  if (custom != null) m.name = plain(custom)
  else if (plain(hover) != plain(ItemStack(st.getItem()).getHoverName())) m.name = plain(hover)
  def lore = st.get(DC.LORE)
  if (lore != null && !lore.lines().isEmpty()) m.lore = java.list(lore.lines()).collect { plain(it) }
  def tip = st.get(DC.TOOLTIP_DISPLAY)
  if (tip != null && tip.hideTooltip()) m.hidden = true
  if (st.isDamageableItem()) { m.damage = st.getDamageValue(); m.maxDamage = st.getMaxDamage() }
  if (full) {
    if (m.name != null) m.nameJson = compJson(custom ?: hover)
    if (lore != null) m.loreJson = java.list(lore.lines()).collect { compJson(it) }
    m.components = java.type('net.minecraft.core.component.DataComponentPatch').CODEC
      .encodeStart(ops(), st.getComponentsPatch()).getOrThrow().toString()
  }
  m
}
def isContainer = { s ->  // AbstractContainerScreen (the bridge has no instanceof for mapped types)
  if (s == null) return false
  try { s.getMenu() != null } catch (ignored) { false }
}
def slotRows = { menu, boolean all ->
  def inv = player.getInventory()
  def rows = []
  java.list(menu.slots).eachWithIndex { slot, i ->
    def st = slot.getItem()
    def own = java.typeName(slot.container) != 'net.minecraft.world.entity.player.Inventory'
    if (all || !st.isEmpty()) rows << [idx: i, menu: own, item: itemInfo(st, false)]
  }
  rows
}
// Widgets of a non-container screen (and the text fields of a container screen), depth first.
def widgets = { scr ->
  def out = []
  def walk
  walk = { el, int depth ->
    if (depth > 6) return
    def w = [type: shortName(el)]
    try { def msg = el.getMessage(); if (msg != null) w.text = plain(msg) } catch (ignored) {}
    try { w.value = el.getValue() } catch (ignored) {}
    try { w.x = el.getX(); w.y = el.getY(); w.w = el.getWidth(); w.h = el.getHeight() } catch (ignored) {}
    try { w.active = el.active } catch (ignored) {}
    if (depth > 0 || w.size() > 1) out << w
    try { java.list(el.children()).each { walk(it, depth + 1) } } catch (ignored) {}
  }
  java.list(scr.children()).each { walk(it, 1) }
  out
}
def screenInfo = { boolean all, boolean full ->
  def s = mc.screen
  if (s == null) return [open: false]
  def m = [open: true, cls: shortName(s), title: plain(s.getTitle())]
  if (full) m.titleJson = compJson(s.getTitle())
  if (isContainer(s)) {
    def menu = s.getMenu()
    m.container = true
    m.containerId = menu.containerId
    m.stateId = menu.getStateId()
    try { m.menuType = BI.MENU.getKey(menu.getType()).toString() } catch (ignored) { m.menuType = shortName(menu) }
    m.slots = slotRows(menu, all)
    m.size = java.list(menu.slots).count { java.typeName(it.container) != 'net.minecraft.world.entity.player.Inventory' }
    m.cursor = itemInfo(menu.getCarried(), full)
    def boxes = widgets(s).findAll { it.containsKey('value') }
    if (boxes) m.widgets = boxes
  } else {
    m.container = false
    m.widgets = widgets(s)
    try { m.lines = java.list(s.messages).collect { it.toString() } } catch (ignored) {}  // sign edit screen
    try { m.line = s.line } catch (ignored) {}
  }
  m
}
