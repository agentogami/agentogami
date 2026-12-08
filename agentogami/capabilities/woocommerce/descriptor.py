"""04.87 / catalog declaration, inert until a trusted host binds a shop."""
from pydantic import BaseModel, ConfigDict, Field

from agentogami.contracts import GuardViolation


# P84 (NET-NEW, docs/REFERENCE-PARAMETERS.md section 16): how long a re-send of the same order-status write is answered from its
# record. A bare `add_capability woocommerce` takes it, so the brain needs no value it cannot know.
DEFAULT_IDEMPOTENCY_WINDOW_S = 600.0


class WooCommerceConfig(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    idempotency_window_s: float = Field(default=DEFAULT_IDEMPOTENCY_WINDOW_S, gt=0, allow_inf_nan=False)


class WooCommerceDescriptor:
    id = "woocommerce"
    version = "1.0.0"
    provides = frozenset({"woocommerce"})
    requires = frozenset()
    config_model = WooCommerceConfig
    # Said when a config names a setting the shop does not have (compose/capabilities._setting_hint)
    setting_hint = ("the shop connector has no read-only form and no tool list: its one write, update_order_status, always waits "
                    "for the client team's approval in the Inbox (or a rule they set there), and the instructions say when the "
                    "agent may ask for it")
    kernel_compat = ">=0.1.0,<2.0.0"

    def __init__(self, *, host=None):
        self._host = host

    def build(self, ctx):
        config = WooCommerceConfig.model_validate(ctx.config)
        host = self._host or getattr(ctx, "_woocommerce", None)
        if host is None:
            raise GuardViolation("WooCommerce requires a trusted fixed shop binding")
        from .adapter import make_parts
        return make_parts(host, idempotency_window_s=config.idempotency_window_s)

    def declared_tools(self, config, *, customer_facing: bool):
        """The ToolSpecs `build` gives for `config`, from `make_parts` itself on a shop-less stand-in host (no address, no
        key, nothing sent; the specs' closures are never called). compose's validate checks their reviewer rules before any shop
        is bound, and the export derives the delivered agent's policy from them."""
        from types import SimpleNamespace
        from .adapter import make_parts
        checked = WooCommerceConfig.model_validate(config if isinstance(config, WooCommerceConfig) else dict(config))
        host = SimpleNamespace(_probe=SimpleNamespace(shop='https://shop.invalid', timeout_s=30.0), customer_facing=customer_facing)
        return tuple(binding.spec for binding in make_parts(host, idempotency_window_s=checked.idempotency_window_s).tools)


descriptor = WooCommerceDescriptor()
_SHIPPED_DESCRIPTOR = descriptor
