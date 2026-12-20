// mc-ai-e2e hud: action bar, title, boss bars, sidebar, tab list and player status. Action bar and
// title are private fields of Gui (overlayMessageString/overlayMessageTime, title/subtitle/
// titleTime), boss bars the private BossHealthOverlay.events map, tab header/footer private
// fields of PlayerTabOverlay; the bridge reads private fields by their Mojang names.
def DS = java.type('net.minecraft.world.scores.DisplaySlot')
def PT = java.type('net.minecraft.world.scores.PlayerTeam')
def full = P.json as boolean
def txt = { c -> c == null ? null : (full ? [text: plain(c), json: compJson(c)] : plain(c)) }
return J(sync {
  def g = mc.gui, out = [:]
  out.actionbar = txt(g.overlayMessageString); out.actionbarVisible = g.overlayMessageTime > 0
  out.title = txt(g.title); out.subtitle = txt(g.subtitle); out.titleVisible = g.titleTime > 0
  out.bossbars = java.list(g.getBossOverlay().events.values()).collect { b ->
    [name: txt(b.getName()), progress: b.getProgress(), color: b.getColor().toString(), overlay: b.getOverlay().toString()] }
  def sbd = level.getScoreboard(), obj = sbd.getDisplayObjective(DS.SIDEBAR)
  if (obj != null) {
    def rows = java.list(sbd.listPlayerScores(obj)).findAll { !it.isHidden() }
      .sort { a, b -> b.value() <=> a.value() ?: a.owner() <=> b.owner() }.take(15)
    out.sidebar = [title: txt(obj.getDisplayName()), lines: rows.collect { e ->
      [text: txt(PT.formatNameForTeam(sbd.getPlayersTeam(e.owner()), e.ownerName())), score: e.value()] }]
  }
  def tab = g.getTabList()
  out.tab = [header: txt(tab.header), footer: txt(tab.footer),
    players: java.list(player.connection.getListedOnlinePlayers()).collect { pi ->
      [name: pi.getProfile().name(), display: txt(tab.getNameForDisplay(pi)),
       gameMode: pi.getGameMode()?.getName(), latency: pi.getLatency()] }.sort { it.name }]
  out.player = [x: player.getX(), y: player.getY(), z: player.getZ(), yaw: player.getYRot(), pitch: player.getXRot(),
    dimension: level.dimension().identifier().toString(), gameMode: mc.gameMode.getPlayerMode().getName(),
    health: player.getHealth(), maxHealth: player.getMaxHealth(), food: player.getFoodData().getFoodLevel(),
    level: player.experienceLevel, xpProgress: player.experienceProgress]
  out
})
