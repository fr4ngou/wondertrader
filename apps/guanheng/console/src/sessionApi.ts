let csrf = ''
let generation = 0

export const sessionExpired = 'guanheng-session-expired'

export function setSessionProof(proof = '') {
  if (csrf !== proof) {
    csrf = proof
    generation++
  }
}

export async function consoleFetch(input: RequestInfo | URL, init?: RequestInit) {
  const issued = generation
  let options = init
  if (csrf && !['GET', 'HEAD'].includes((init?.method ?? 'GET').toUpperCase())) {
    const headers = new Headers(init?.headers)
    headers.set('X-Guanheng-CSRF', csrf)
    options = { ...init, headers, mode: 'same-origin', credentials: 'same-origin' }
  }
  const response = await fetch(input, options)
  if (response.status === 401 && csrf && generation === issued) {
    setSessionProof()
    window.dispatchEvent(new Event(sessionExpired))
  }
  return response
}
