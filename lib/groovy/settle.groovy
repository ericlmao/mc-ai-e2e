// mc-ai-e2e camera, after a join: wait until the player is in the world with no screen open
// ("Loading terrain..." stays up a moment after mc_wait_until_in_world returns), then clear what
// every join leaves on screen (the "Chat messages can't be verified" toast, titles, chat) and
// return the name and UUID the server logged the client in with, and the offline UUID of the name.
def deadline = System.currentTimeMillis() + (P.timeoutMs ?: 15000)
def r = null
while (true) {
  r = sync {
    if (player == null || mc.level == null) return [waiting: 'not in a world']
    if (mc.screen != null) return [waiting: mc.screen.getClass().getMethod('getMojangType').invoke(mc.screen)]
    // commands are checked against the server's command tree before they are sent: one typed
    // before the tree arrived is silently dropped
    if (player.connection.getCommands().getRoot().getChildren().size() == 0) return [waiting: 'the command tree']
    [ok: true]
  }
  if (r.ok || System.currentTimeMillis() > deadline) break
  Thread.sleep(100)
}
if (!r.ok) return J([error: "not in the world with no screen open after ${P.timeoutMs ?: 15000} ms (${r.waiting})"])
// The first join of a fresh client asks Mojang for a chat key pair (it fails offline); commands
// sent before that answer can be lost, so wait for it (it is cached for later joins).
def keys = sync { mc.getProfileKeyPairManager().prepareKeyPair() }
while (!keys.isDone() && System.currentTimeMillis() < deadline) Thread.sleep(100)
Thread.sleep(400)  // the toast arrives with the first chat-session packets
return J(sync {
  mc.getToastManager().clear()
  mc.gui.clearTitles()
  mc.gui.getChat().clearMessages(false)
  def gp = player.connection.getLocalGameProfile()  // authlib 7: a record (name(), id())
  def name, id
  try { name = gp.name(); id = gp.id() } catch (e) { name = gp.getName(); id = gp.getId() }
  [name: name, uuid: id.toString(), user: mc.getUser().getName(),
   offline: UUID.nameUUIDFromBytes(('OfflinePlayer:' + name).getBytes('UTF-8')).toString()]
})
