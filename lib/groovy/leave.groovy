// mc-ai-e2e rejoin, first step: drop the connection as a lost connection does (the client shows its
// DisconnectedScreen). mc_leave_server waits for a title screen that never comes on 1.21.11.
def C = java.type('net.minecraft.network.chat.Component')
return J(sync {
  if (player == null) { mc.setScreen(null); return [left: false] }
  player.closeContainer()  // a menu left open would stay on screen in the next world
  mc.setScreen(null)
  player.connection.getConnection().disconnect(C.literal('mc-ai-e2e rejoin'))
  [left: true]
})
