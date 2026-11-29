# apps/produits_stocks/services.py

from django.core.exceptions import ValidationError
from .models import ProductVariant

def resolve_variant(product, variant_id):
    """
    Retourne la ProductVariant validée ou None.
    Lève ValidationError si incohérence.
    """
    if variant_id in (None, '', 0):
        if product.has_variants:
            raise ValidationError(
                f"Le produit '{product.name}' a des variantes : "
                "variant_id est requis.")
        return None
    
    try:
        variant = ProductVariant.objects.get(id=variant_id)
    except ProductVariant.DoesNotExist:
        raise ValidationError("Variante introuvable.")
    
    if variant.product_id != product.id:
        raise ValidationError(
            "La variante n'appartient pas au produit sélectionné.")
    
    if not product.has_variants:
        raise ValidationError(
            f"Le produit '{product.name}' n'a pas de variantes.")
    
    return variant