// mc-ai-e2e item: one item (P.where cursor|held|offhand|slot, P.slot) with its data components as
// JSON strings (each component's codec with JsonOps: the form the bot host converts its data to).
// P.only: component ids to report (absent ones as null); P.defaults: also the item type's defaults.
// A slot index refers to the open container menu, else to the player inventory (0-35, 36-39
// armour feet..head, 40 offhand).
return J(sync {
  def st, where = P.where
  def scr = mc.screen
  def menu = isContainer(scr) ? scr.getMenu() : null
  if (where == 'cursor') st = (menu ?: player.containerMenu).getCarried()
  else if (where == 'held') st = player.getMainHandItem()
  else if (where == 'offhand') st = player.getOffhandItem()
  else {
    int i = P.slot as int
    if (menu != null) {
      int n = java.list(menu.slots).size()
      if (i < 0 || i >= n) return [error: "slot ${i} is outside this menu (0-${n - 1}); for the offhand use `item offhand`"]
      st = menu.getSlot(i).getItem()
      where = "menu slot ${i}"
    } else {
      def inv = player.getInventory()
      if (i < 0 || i > 40) return [error: "slot ${i} is outside the player inventory (0-40: 0-35 items, 36-39 armour, 40 offhand)"]
      st = inv.getItem(i)
      where = "inventory slot ${i}"
    }
  }
  def m = [where: where]
  if (st == null || st.isEmpty()) return m
  m.item = itemInfo(st, false)
  def ctx = ops()
  def enc = { type, value ->
    try { type.codecOrThrow().encodeStart(ctx, value).getOrThrow().toString() } catch (e) { "<not serialisable: ${shortName(value)}>" }
  }
  def patched = [:]
  java.list(st.getComponentsPatch().entrySet()).each { e ->
    patched[BI.DATA_COMPONENT_TYPE.getKey(e.getKey()).toString()] = e.getValue().isPresent()
  }
  def comps = [:]
  java.list(st.getComponents()).each { tc ->
    def key = BI.DATA_COMPONENT_TYPE.getKey(tc.type()).toString()
    if (P.only != null ? P.only.contains(key) : (P.defaults || patched.containsKey(key))) comps[key] = enc(tc.type(), tc.value())
  }
  patched.findAll { k, present -> !present }.each { k, _ -> if (P.only == null || P.only.contains(k)) m.removed = (m.removed ?: []) + [k] }
  if (P.only != null) P.only.each { k -> if (!comps.containsKey(k)) comps[k] = null }
  m.components = comps
  m.defaultsHidden = P.only == null && !P.defaults ? java.list(st.getComponents()).size() - comps.size() : 0
  m
})
