// mc-ai-e2e run <run> type text='...' [clear=true] [enter=true]
// Type into the open screen's focused widget as the keyboard does (Screen.charTyped per code
// point; clear=true first presses Ctrl+A and Backspace; enter=true then presses Enter). Works for the anvil name field, sign lines, chat
// and book pages. Returns the screen afterwards (sign lines, text field values).
def CE = java.type('net.minecraft.client.input.CharacterEvent')
def KE = java.type('net.minecraft.client.input.KeyEvent')
if (sync { mc.screen == null }) return J([error: 'no screen open'])
sync {
  if (P.clear) { mc.screen.keyPressed(KE(65, 30, 2)); mc.screen.keyPressed(KE(259, 14, 0)) }  // Ctrl+A, Backspace
  P.text.toString().codePoints().toArray().each { cp -> mc.screen.charTyped(CE(cp as int, 0)) }
  if (P.enter) mc.screen.keyPressed(KE(257, 28, 0))  // GLFW_KEY_ENTER
}
Thread.sleep(100)
return J(sync { def i = screenInfo(false, false); i.remove('slots'); i })
