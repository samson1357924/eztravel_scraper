import { StrictMode } from "react"
import { createRoot } from "react-dom/client"
import { BrowserRouter } from "react-router-dom"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import App from "./App"
import "./styles.css"

const client = new QueryClient({
  defaultOptions: {
    queries: { retry: false, refetchInterval: 15_000, staleTime: 2_000 },
    mutations: { retry: false, gcTime: 0 },
  },
})

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={client}>
      <BrowserRouter><App /></BrowserRouter>
    </QueryClientProvider>
  </StrictMode>
)
