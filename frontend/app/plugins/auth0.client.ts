import { createAuth0 } from '@auth0/auth0-vue'
import { until } from '@vueuse/core'
import { isPlatformApiRequest } from '../utils/api-auth'

export default defineNuxtPlugin((nuxtApp) => {
  const config = useRuntimeConfig()
  const auth0 = createAuth0({
    domain: config.public.auth0Domain,
    clientId: config.public.auth0ClientId,
    useRefreshTokens: true,
    cacheLocation: 'localstorage',
    authorizationParams: {
      redirect_uri: window.location.origin,
      audience: config.public.auth0Audience,
    },
  })
  nuxtApp.vueApp.use(auth0)

  // Only the configured Platform API receives the Platform audience token.
  // Other destinations (e.g. the public api.biosimulators.org) are left untouched.
  globalThis.$fetch = $fetch.create({
    async onRequest({ request, options }) {
      if (!isPlatformApiRequest(request, options.baseURL, config.public.api_url, window.location.origin)) return

      // An explicit credentials: 'omit' marks a public read (the simulators pages, the
      // ontologies, the run precheck). Those routes resolve no identity, so a token buys
      // nothing, and waiting for Auth0's session restore would make public pages wait on
      // Auth0 being up. Never use 'omit' for a Platform route that needs the caller.
      if (options.credentials === 'omit') return

      if (options.credentials === undefined) {
        options.credentials = 'include'
      }

      // The session is restored asynchronously; requests made during page load would
      // otherwise go out anonymous even for a signed-in user
      if (auth0.isLoading.value) {
        await until(auth0.isLoading).toBe(false)
      }

      if (auth0.isAuthenticated.value) {
        try {
          const token = await auth0.getAccessTokenSilently({
            authorizationParams: {
              audience: config.public.auth0Audience,
            },
          })
          if (token) {
            const headers = new Headers(options.headers)
            if (!headers.has('Authorization')) {
              headers.set('Authorization', `Bearer ${token}`)
            }
            options.headers = headers
          }
        } catch {
          // Non-fatal if token retrieval fails; proceeds unauthenticated
        }
      }
    },
  })
})
