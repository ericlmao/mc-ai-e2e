// mc-ai-e2e hotbar: select hotbar slot P.slot (0-8); MultiPlayerGameMode sends it on the next tick.
return J(sync {
  player.getInventory().setSelectedSlot(P.slot as int)
  [selected: player.getInventory().getSelectedSlot(), held: itemInfo(player.getMainHandItem(), false)]
})
