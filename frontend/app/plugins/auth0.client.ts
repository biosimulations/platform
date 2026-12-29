import { createAuth0 } from '@auth0/auth0-vue'
import { until } from '@vueuse/core'
import { isPlatformApiRequest, isSignInRequired } from '../utils/api-auth'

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

  const router = useRouter()

  // Requests fail together when a session dies; only the first may start the redirect, since
  // each one overwrites the transaction Auth0 checks on the way back.
  let redirecting = false
  // Coming back with the Back button can restore this page with its state intact
  window.addEventListener('pageshow', (event) => {
    if (event.persisted) redirecting = false
  })

  async function signInAgain() {
    if (redirecting) return
    redirecting = true
    try {
      await auth0.loginWithRedirect({ appState: { target: router.currentRoute.value.fullPath } })
    } catch (error) {
      redirecting = false
      console.error('Could not start the Auth0 sign-in:', error)
    }
  }

  // Resolves to a usable token or throws; a throw here stops the request from being sent.
  async function getPlatformToken(): Promise<string> {
    let failure: unknown
    try {
      const token = await auth0.getAccessTokenSilently({
        authorizationParams: {
          audience: config.public.auth0Audience,
        },
      })
      if (token) return token
      failure = new Error('Auth0 returned an empty access token')
    } catch (error) {
      failure = error
    }
    console.error('Platform request not sent, no access token for the signed-in user:', failure)

    // The SDK reports some dead sessions only by clearing its local one (e.g. an empty token)
    if (isSignInRequired(failure) || !auth0.isAuthenticated.value) {
      await signInAgain()
      throw new Error('Your session has expired. Please sign in again.', { cause: failure })
    }
    throw new Error('Your sign-in could not be confirmed, so the request was not sent. Check your connection and try again.', { cause: failure })
  }

  // Latched, because the SDK can clear isAuthenticated when a token request fails: read live,
  // the page's next request would look signed out and be sent anonymously.
  let signedIn = false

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

      if (auth0.isAuthenticated.value) signedIn = true
      if (!signedIn) return

      // The backend treats a missing header as an anonymous caller, so a signed-in user's
      // request must carry a token or not be sent at all
      const token = await getPlatformToken()
      const headers = new Headers(options.headers)
      if (!headers.has('Authorization')) {
        headers.set('Authorization', `Bearer ${token}`)
      }
      options.headers = headers
    },
  })
})
