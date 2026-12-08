---
name: shop-agent
description: Building an agent for a WooCommerce shop (products, a customer's own orders, order status).
---
# A shop agent (WooCommerce)

The shop connector (capability woocommerce) gives product search, a signed-in customer's own orders and account, a
customer list for staff only, and one write, an order's status, which waits for the client's staff each time. A visitor
who is not signed in to the shop is asked to sign in instead of seeing an order, so on a site that does not sign
customers in, the agent is about products and policies. It reads with this server's own shop key pair, one shop per
server.

In one shop the orders lived in custom tables the connector cannot read; a read-only login to the shop's database with
named queries is the other route. Refunds, carriers and delivery dates are outside the connector, so what the agent says
about them comes from the client's policy documents or a hand-off.
