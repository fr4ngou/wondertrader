/** Let the Android container save authenticated exports with the system file picker. */
export function downloadInAndroid(path: string) {
  if (!navigator.userAgent.includes(' GuanhengAndroid/')) return false
  const target = new URL(path, window.location.origin)
  if (target.origin !== window.location.origin) return false
  const link = document.createElement('a')
  link.href = target.href
  document.body.appendChild(link)
  try { link.click() } finally { link.remove() }
  return true
}
