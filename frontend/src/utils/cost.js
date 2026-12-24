/**
 * Show a cost without hiding what it leaves out: "$1.2000+" when some tokens came
 * from a model without a price, "Unpriced" when all of them did.
 */
export function formatCost(costUsd, unpricedTokens) {
  const cost = costUsd ?? 0
  if (!unpricedTokens) return `$${cost.toFixed(4)}`
  return cost > 0 ? `$${cost.toFixed(4)}+` : 'Unpriced'
}
