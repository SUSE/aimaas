// Must be imported before the router: vue-router captures the URL (and would restore the
// token-bearing fragment, or miss the restored page) as soon as it is created.
import { api } from "@/composables/api";

api.consumeOidcRedirect();
api.restoreAfterLogout();
