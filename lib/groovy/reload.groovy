// mc-ai-e2e reload [--pack PATH] (use `mc-ai-e2e reload`, which copies the pack first).
// Reloads the resource packs as F3+T does (core shaders, post effects, textures, models), with
// P.pack (a pack id, file/<name>) selected on top, and waits until the loading overlay is gone.
// A pack that fails to load (a shader that does not compile) makes the client drop every pack.
def deadline = System.currentTimeMillis() + ((P.timeoutMs ?: 120000) as long)
def started = System.currentTimeMillis()
def before = sync {
  def repo = mc.getResourcePackRepository()
  repo.reload()
  if (P.pack != null) {
    if (!java.list(repo.getAvailableIds()).contains(P.pack)) return [error: 'the client does not list ' + P.pack + ' as a resource pack']
    def ids = new ArrayList(java.list(repo.getSelectedIds()))
    ids.remove(P.pack)
    ids.add(P.pack)
    repo.setSelected(ids)
  }
  def ids = new ArrayList(java.list(repo.getSelectedIds()))
  mc.reloadResourcePacks()
  [selected: ids]
}
if (before.error) return J(before)
// The overlay goes when the reload is done; a failed reload starts a recovery reload first.
def settled = 0
while (System.currentTimeMillis() < deadline && settled < 5) {
  Thread.sleep(100)
  settled = sync { mc.getOverlay() == null } ? settled + 1 : 0
}
if (settled < 5) return J([error: 'the reload did not finish within ' + (P.timeoutMs ?: 120000) + ' ms'])
def after = sync { new ArrayList(java.list(mc.getResourcePackRepository().getSelectedIds())) }
// The resource pack format this client reads (pack.mcmeta), an int or a major.minor record.
def fmt = java.type('net.minecraft.SharedConstants').getCurrentVersion()
  .packVersion(java.type('net.minecraft.server.packs.PackType').CLIENT_RESOURCES)
fmt = fmt instanceof Number ? fmt : fmt.major()
return J([ok: true, ms: System.currentTimeMillis() - started, before: before.selected, selected: after,
          pack: P.pack, packActive: P.pack == null ? null : after.contains(P.pack), packFormat: fmt])
