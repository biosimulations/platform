/**
 * Registry text that is safe to link: the value itself when it is an absolute http(s) URL, else null.
 * The backend already drops other schemes from its URL fields (HttpUrlStr in simulators/models.py);
 * this is the second layer, and the only one for text that is not a URL field, such as a package name.
 */
export function safeHref(value: string | null | undefined): string | null {
  if (!value) return null
  try {
    return ['http:', 'https:'].includes(new URL(value).protocol) ? value : null
  } catch {
    return null
  }
}
