-- Omarchy creates ~/Projects. Keep Snacks' other defaults only where they
-- exist, since fd reports every missing search path.
local dev = { "~/Projects" }

for _, dir in ipairs({ "~/dev", "~/projects" }) do
  if vim.fn.isdirectory(vim.fn.expand(dir)) == 1 then
    table.insert(dev, dir)
  end
end

return {
  "folke/snacks.nvim",
  opts = {
    picker = {
      sources = {
        projects = {
          dev = dev,
        },
      },
    },
  },
}
