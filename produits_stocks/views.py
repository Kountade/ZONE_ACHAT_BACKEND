# apps/produits_stocks/views.py
# ============================================================
# VIEWS - Support complet des variantes
# ✅ FIX CRITIQUE : Subquery pour les annotations agrégées
#    (évite le produit cartésien stocks × lots qui faisait
#     que current_stock_annotated était multiplié par
#     le nombre de lots → 20+20 affiché comme 80)
# ✅ DELETE variante idempotent + fallback soft-delete
# ============================================================

import uuid
import datetime as dt
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction, IntegrityError
from django.db.models import (
    Q, Sum, F, Count, Prefetch, ProtectedError,
    OuterRef, Subquery,  # ✅ AJOUT pour Subquery
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from rest_framework import viewsets, status, permissions
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser

from .models import (
    Category, UnitMeasure, Product, Warehouse, Lot, Stock,
    StockMovement, ExpiryAlert, Inventory, InventoryLine,
    Transfer, TransferItem,
    ProductOption, ProductOptionValue, ProductVariant,
)
from .serializers import (
    CategorySerializer, CategoryListSerializer,
    UnitMeasureSerializer,
    ProductLiteSerializer, ProductListSerializer,
    ProductDetailSerializer, ProductWriteSerializer,
    ProductOptionSerializer, ProductOptionValueSerializer,
    ProductVariantSerializer, ProductVariantWriteSerializer,
    WarehouseSerializer, WarehouseListSerializer,
    LotListSerializer, LotDetailSerializer, LotWriteSerializer,
    StockSerializer, StockDetailSerializer,
    StockMovementSerializer, StockMovementCreateSerializer,
    ExpiryAlertSerializer,
    InventorySerializer, InventoryListSerializer,
    InventoryCreateSerializer, InventoryLineSerializer,
    InventoryLineUpdateSerializer,
    TransferSerializer, TransferRequestSerializer,
    TransferResponseSerializer,
    ManualStockAddSerializer,
)
from users.permissions import IsAdmin, IsGestionnaire, IsMagasinier

from .pagination import (
    ProductPagination, StockPagination,
    MovementPagination, LotPagination, LargePagination
)


# ============================================================
# HELPERS
# ============================================================
def _integrity_error_response(e):
    """Réponse 400 standardisée pour IntegrityError."""
    return Response(
        {
            "detail": "Doublon détecté en base (SKU, code-barres, "
                      "ou autre contrainte d'unicité).",
            "error": str(e),
        },
        status=status.HTTP_400_BAD_REQUEST,
    )


def _truthy(value):
    """Accepte True / 'true' / 'True' / 1 / '1'."""
    return value in (True, 'true', 'True', 1, '1')


def _stock_total_subquery():
    """
    Subquery : somme des stocks d'un produit (toutes variantes confondues).
    ✅ Évite le produit cartésien avec les JOIN sur `lots`.
    """
    return (
        Stock.objects
        .filter(product=OuterRef('pk'))
        .values('product')
        .annotate(total=Sum('quantity'))
        .values('total')
    )


def _lots_count_subquery(status_value):
    """Subquery : nombre de lots d'un produit ayant un statut donné."""
    return (
        Lot.objects
        .filter(product=OuterRef('pk'), status=status_value)
        .values('product')
        .annotate(c=Count('id'))
        .values('c')
    )


# ============================================================
# CATEGORY VIEWSET
# ============================================================
class CategoryViewSet(viewsets.ModelViewSet):
    queryset = Category.objects.all()
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = LargePagination
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_serializer_class(self):
        if self.action == 'list':
            return CategoryListSerializer
        return CategorySerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['request'] = self.request
        return context

    def get_queryset(self):
        queryset = (
            Category.objects
            .select_related('parent', 'created_by')
            .annotate(
                children_count_annotated=Count(
                    'children', filter=Q(children__is_active=True), distinct=True),
                products_count_annotated=Count(
                    'products', filter=Q(products__status='active'), distinct=True),
            )
            .order_by('name')
        )
        active = self.request.query_params.get('active')
        if active == 'true':
            queryset = queryset.filter(is_active=True)
        parent_id = self.request.query_params.get('parent')
        if parent_id == 'null':
            queryset = queryset.filter(parent__isnull=True)
        elif parent_id:
            queryset = queryset.filter(parent_id=parent_id)
        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) | Q(code__icontains=search))
        return queryset

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)


# ============================================================
# UNIT MEASURE VIEWSET
# ============================================================
class UnitMeasureViewSet(viewsets.ModelViewSet):
    queryset = UnitMeasure.objects.all()
    serializer_class = UnitMeasureSerializer
    permission_classes = [permissions.IsAuthenticated, IsAdmin]
    pagination_class = LargePagination


# ============================================================
# PRODUCT VIEWSET
# ============================================================
class ProductViewSet(viewsets.ModelViewSet):
    queryset = Product.objects.all()
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = ProductPagination
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_serializer_class(self):
        if self.action == 'list':
            return ProductListSerializer
        elif self.action in ['create', 'update', 'partial_update']:
            return ProductWriteSerializer
        return ProductDetailSerializer

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['request'] = self.request
        return context

    def get_queryset(self):
        # ✅ FIX CRITIQUE : Subqueries au lieu de Sum/Count conjoints
        #    pour éviter le produit cartésien stocks × lots
        queryset = (
            Product.objects
            .select_related('category', 'unit', 'created_by')
            .prefetch_related(
                'options__values',
                Prefetch('variants',
                         queryset=ProductVariant.objects
                         .prefetch_related('option_values__option')),
            )
            .annotate(
                current_stock_annotated=Coalesce(
                    Subquery(_stock_total_subquery()), 0),
                expired_lots_annotated=Coalesce(
                    Subquery(_lots_count_subquery('expired')), 0),
                expiring_lots_annotated=Coalesce(
                    Subquery(_lots_count_subquery('expiring')), 0),
            )
            .order_by('name')
        )

        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(code__icontains=search) |
                Q(barcode__icontains=search)
            )
        category = self.request.query_params.get('category')
        if category:
            queryset = queryset.filter(category_id=category)
        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        low_stock = self.request.query_params.get('low_stock')
        if low_stock == 'true':
            queryset = queryset.annotate(
                low_stock_calc=F('current_stock_annotated') - F('min_stock')
            ).filter(low_stock_calc__lte=0, min_stock__gt=0)
        has_expiry = self.request.query_params.get('has_expiry')
        if has_expiry == 'true':
            queryset = queryset.filter(has_expiry=True)
        is_featured = self.request.query_params.get('is_featured')
        if is_featured == 'true':
            queryset = queryset.filter(is_featured=True)
        has_variants = self.request.query_params.get('has_variants')
        if has_variants == 'true':
            queryset = queryset.filter(has_variants=True)
        elif has_variants == 'false':
            queryset = queryset.filter(has_variants=False)

        return queryset

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    # ------------------------------------------------------------
    # ACTIONS : LOTS / EXPIRATIONS
    # ------------------------------------------------------------
    @action(detail=True, methods=['get'])
    def lots(self, request, pk=None):
        product = self.get_object()
        lots = (product.lots
                .select_related('product', 'warehouse', 'unit', 'variant')
                .order_by('expiry_date'))
        serializer = LotListSerializer(lots, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['get'])
    def expiring_lots(self, request, pk=None):
        product = self.get_object()
        alert_date = date.today() + timedelta(days=product.alert_days)
        lots = (product.lots
                .select_related('product', 'warehouse', 'unit', 'variant')
                .filter(
                    expiry_date__lte=alert_date,
                    expiry_date__gte=date.today(),
                    current_quantity__gt=0)
                .order_by('expiry_date'))
        serializer = LotListSerializer(lots, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def expiring_soon(self, request):
        alert_date = date.today() + timedelta(days=30)
        expiring_lots_prefetch = Prefetch(
            'lots',
            queryset=(Lot.objects
                      .select_related('warehouse', 'unit', 'variant')
                      .filter(
                          expiry_date__lte=alert_date,
                          expiry_date__gte=date.today(),
                          current_quantity__gt=0)
                      .order_by('expiry_date')),
            to_attr='expiring_lots_list'
        )
        products = (Product.objects
                    .filter(has_expiry=True)
                    .select_related('category', 'unit')
                    .prefetch_related(expiring_lots_prefetch)
                    .annotate(expiring_count=Count(
                        'lots',
                        filter=(Q(lots__expiry_date__lte=alert_date) &
                                Q(lots__expiry_date__gte=date.today()) &
                                Q(lots__current_quantity__gt=0)),
                        distinct=True))
                    .filter(expiring_count__gt=0))
        result = []
        for product in products:
            lots = getattr(product, 'expiring_lots_list', [])
            total_qty = sum(lot.current_quantity for lot in lots)
            result.append({
                'product': ProductListSerializer(product, context={'request': request}).data,
                'expiring_lots': LotListSerializer(lots, many=True).data,
                'total_quantity': total_qty
            })
        return Response(result)

    @action(detail=False, methods=['get'])
    def low_stock_list(self, request):
        # ✅ FIX : Subquery + Coalesce pour éviter les NULL
        products = (Product.objects
                    .filter(min_stock__gt=0)
                    .select_related('category', 'unit')
                    .annotate(
                        current_stock_annotated=Coalesce(
                            Subquery(_stock_total_subquery()), 0)
                    )
                    .filter(current_stock_annotated__lte=F('min_stock')))
        result = []
        for product in products:
            current_stock = product.current_stock_annotated or 0
            result.append({
                'product': ProductListSerializer(product, context={'request': request}).data,
                'current_stock': current_stock,
                'min_stock': product.min_stock,
                'difference': current_stock - product.min_stock
            })
        return Response(result)

    # ------------------------------------------------------------
    # ACTIONS : VARIANTS & OPTIONS
    # ------------------------------------------------------------
    @action(detail=True, methods=['get'])
    def variants(self, request, pk=None):
        """GET /products/{id}/variants/"""
        product = self.get_object()
        qs = product.variants.prefetch_related('option_values__option')
        serializer = ProductVariantSerializer(
            qs, many=True, context={'request': request})
        return Response(serializer.data)

    @action(detail=True, methods=['post'], url_path='add-variant')
    def add_variant(self, request, pk=None):
        """POST /products/{id}/add-variant/"""
        product = self.get_object()
        serializer = ProductVariantWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                if _truthy(request.data.get('is_default')):
                    ProductVariant.objects.filter(
                        product_id=product.id
                    ).update(is_default=False)

                variant = serializer.save(product=product)

                if not ProductVariant.objects.filter(
                        product_id=product.id, is_default=True).exists():
                    variant.is_default = True
                    variant.save(update_fields=['is_default'])

                if not product.has_variants:
                    product.has_variants = True
                    product.save(update_fields=['has_variants'])
        except IntegrityError as e:
            return _integrity_error_response(e)

        return Response(
            ProductVariantSerializer(
                variant, context={'request': request}).data,
            status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get', 'patch', 'put', 'delete'],
            url_path=r'variants/(?P<variant_id>\d+)')
    def variant_detail(self, request, pk=None, variant_id=None):
        """
        GET    /products/{id}/variants/{vid}/
        PATCH  /products/{id}/variants/{vid}/
        PUT    /products/{id}/variants/{vid}/
        DELETE /products/{id}/variants/{vid}/[?force=true]
        """
        product = self.get_object()

        # ------------------------------------------------------
        # DELETE idempotent
        # ------------------------------------------------------
        if request.method == 'DELETE':
            try:
                variant = product.variants.get(id=variant_id)
            except ProductVariant.DoesNotExist:
                return Response(status=status.HTTP_204_NO_CONTENT)

            force = _truthy(request.query_params.get('force'))

            total_stock = variant.stocks.aggregate(
                total=Sum('quantity'))['total'] or 0
            has_active_lots = variant.lots.filter(
                current_quantity__gt=0).exists()

            if (total_stock > 0 or has_active_lots) and not force:
                return Response({
                    "error": "Cette variante possède du stock actif.",
                    "detail": "Ajoutez ?force=true pour supprimer/soft-delete.",
                    "stock": total_stock,
                    "has_active_lots": has_active_lots,
                }, status=status.HTTP_400_BAD_REQUEST)

            was_default = variant.is_default
            try:
                with transaction.atomic():
                    variant.delete()

                    if was_default:
                        next_variant = (
                            ProductVariant.objects
                            .filter(product_id=product.id, is_active=True)
                            .exclude(id=variant_id)
                            .first()
                        )
                        if next_variant is None:
                            next_variant = (
                                ProductVariant.objects
                                .filter(product_id=product.id)
                                .exclude(id=variant_id)
                                .first()
                            )
                        if next_variant is not None:
                            next_variant.is_default = True
                            next_variant.save(update_fields=['is_default'])

                    if not ProductVariant.objects.filter(
                            product_id=product.id).exists():
                        product.has_variants = False
                        product.save(update_fields=['has_variants'])

                return Response(status=status.HTTP_204_NO_CONTENT)

            except ProtectedError:
                variant.is_active = False
                variant.is_default = False
                variant.save(update_fields=['is_active', 'is_default'])
                return Response({
                    "detail": (
                        "La variante est référencée par des documents "
                        "(commandes, réceptions ou ventes). "
                        "Elle a été DÉSACTIVÉE au lieu d'être supprimée, "
                        "pour préserver l'historique."
                    ),
                    "soft_deleted": True,
                    "is_active": False,
                }, status=status.HTTP_200_OK)

            except IntegrityError as e:
                return _integrity_error_response(e)

        # ------------------------------------------------------
        # GET / PATCH / PUT
        # ------------------------------------------------------
        try:
            variant = product.variants.prefetch_related(
                'option_values__option'
            ).get(id=variant_id)
        except ProductVariant.DoesNotExist:
            return Response({"error": "Variante non trouvée"},
                            status=status.HTTP_404_NOT_FOUND)

        if request.method == 'GET':
            return Response(ProductVariantSerializer(
                variant, context={'request': request}).data)

        partial = (request.method == 'PATCH')
        serializer = ProductVariantWriteSerializer(
            variant, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                if _truthy(request.data.get('is_default')):
                    ProductVariant.objects.filter(
                        product_id=product.id
                    ).exclude(id=variant_id).update(is_default=False)
                serializer.save()
        except IntegrityError as e:
            return _integrity_error_response(e)

        variant.refresh_from_db()
        return Response(ProductVariantSerializer(
            variant, context={'request': request}).data)

    @action(detail=True, methods=['post'],
            url_path=r'variants/(?P<variant_id>\d+)/set-default')
    def set_variant_default(self, request, pk=None, variant_id=None):
        """POST /products/{id}/variants/{variant_id}/set-default/"""
        product = self.get_object()
        try:
            variant = product.variants.get(id=variant_id)
        except ProductVariant.DoesNotExist:
            return Response({"error": "Variante non trouvée"},
                            status=status.HTTP_404_NOT_FOUND)
        with transaction.atomic():
            ProductVariant.objects.filter(
                product_id=product.id
            ).update(is_default=False)
            variant.is_default = True
            variant.save(update_fields=['is_default'])
        return Response(ProductVariantSerializer(
            variant, context={'request': request}).data)

    @action(detail=True, methods=['post'],
            url_path=r'variants/(?P<variant_id>\d+)/toggle-active')
    def toggle_variant_active(self, request, pk=None, variant_id=None):
        """POST /products/{id}/variants/{variant_id}/toggle-active/"""
        product = self.get_object()
        try:
            variant = product.variants.get(id=variant_id)
        except ProductVariant.DoesNotExist:
            return Response({"error": "Variante non trouvée"},
                            status=status.HTTP_404_NOT_FOUND)
        variant.is_active = not variant.is_active
        variant.save(update_fields=['is_active'])
        return Response(ProductVariantSerializer(
            variant, context={'request': request}).data)

    @action(detail=True, methods=['post'],
            url_path=r'variants/(?P<variant_id>\d+)/set-option-values')
    def set_variant_option_values(self, request, pk=None, variant_id=None):
        """
        POST /products/{id}/variants/{variant_id}/set-option-values/
        Body: { "option_value_ids": [1, 2, 3] }
        """
        product = self.get_object()
        try:
            variant = product.variants.get(id=variant_id)
        except ProductVariant.DoesNotExist:
            return Response({"error": "Variante non trouvée"},
                            status=status.HTTP_404_NOT_FOUND)

        value_ids = request.data.get('option_value_ids')
        if not isinstance(value_ids, list):
            return Response(
                {"error": "option_value_ids doit être une liste."},
                status=status.HTTP_400_BAD_REQUEST)

        allowed = list(ProductOptionValue.objects.filter(
            option__product=product, id__in=value_ids
        ).values_list('id', flat=True))
        if len(allowed) != len(set(value_ids)):
            return Response(
                {"error": "Certaines valeurs d'option n'appartiennent pas à ce produit."},
                status=status.HTTP_400_BAD_REQUEST)

        variant.option_values.set(allowed)
        variant.refresh_from_db()
        return Response(ProductVariantSerializer(
            variant, context={'request': request}).data)

    @action(detail=True, methods=['get'])
    def options(self, request, pk=None):
        """GET /products/{id}/options/"""
        product = self.get_object()
        serializer = ProductOptionSerializer(
            product.options.prefetch_related('values'), many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['post'], url_path='add-option')
    def add_option(self, request, pk=None):
        """POST /products/{id}/add-option/"""
        product = self.get_object()
        name = request.data.get('name')
        values = request.data.get('values', [])
        if not name:
            return Response({"error": "Le nom de l'option est requis."},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                option, _ = ProductOption.objects.get_or_create(
                    product=product, name=name)
                for i, val in enumerate(values):
                    ProductOptionValue.objects.get_or_create(
                        option=option, value=val, defaults={'position': i})
                product.has_variants = True
                product.save(update_fields=['has_variants'])
        except IntegrityError as e:
            return _integrity_error_response(e)

        return Response(
            ProductOptionSerializer(option).data,
            status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'], url_path='create-with-variants')
    def create_with_variants(self, request):
        """POST /products/create-with-variants/"""
        product_data = request.data.get('product')
        options_data = request.data.get('options', [])
        variants_data = request.data.get('variants', [])

        if not product_data:
            return Response({"error": "Données produit requises."},
                            status=status.HTTP_400_BAD_REQUEST)

        seen_skus = set()
        seen_barcodes = set()
        for idx, v in enumerate(variants_data):
            sku = (v.get('sku') or '').strip()
            if not sku:
                return Response(
                    {"error": f"Variante #{idx + 1} : le SKU est obligatoire."},
                    status=status.HTTP_400_BAD_REQUEST)
            if sku in seen_skus:
                return Response(
                    {"error": f"SKU en doublon dans le payload : {sku}"},
                    status=status.HTTP_400_BAD_REQUEST)
            seen_skus.add(sku)

            bc = (v.get('barcode') or '').strip() or None
            if bc:
                if bc in seen_barcodes:
                    return Response(
                        {"error": f"Code-barres en doublon dans le payload : {bc}"},
                        status=status.HTTP_400_BAD_REQUEST)
                if ProductVariant.objects.filter(barcode=bc).exists():
                    return Response(
                        {"error": f"Code-barres déjà utilisé : {bc}"},
                        status=status.HTTP_400_BAD_REQUEST)
                seen_barcodes.add(bc)

        product_serializer = ProductWriteSerializer(
            data=product_data, context={'request': request})
        product_serializer.is_valid(raise_exception=True)

        try:
            with transaction.atomic():
                product = product_serializer.save(
                    created_by=request.user,
                    has_variants=bool(options_data or variants_data)
                )

                value_map = {}
                for i, opt in enumerate(options_data):
                    option = ProductOption.objects.create(
                        product=product, name=opt['name'], position=i)
                    for j, val in enumerate(opt.get('values', [])):
                        pov = ProductOptionValue.objects.create(
                            option=option, value=val, position=j)
                        value_map[(opt['name'], val)] = pov

                created_variants = []
                for v in variants_data:
                    v_serializer = ProductVariantWriteSerializer(data={
                        'sku': v['sku'],
                        'barcode': v.get('barcode'),
                        'purchase_price': v.get('purchase_price'),
                        'selling_price': v.get('selling_price'),
                        'wholesale_price': v.get('wholesale_price'),
                        'promo_price': v.get('promo_price'),
                        'is_default': v.get('is_default', False),
                    })
                    v_serializer.is_valid(raise_exception=True)
                    variant = v_serializer.save(product=product)

                    for opt_idx, combo_val in enumerate(v.get('option_values', [])):
                        if opt_idx >= len(options_data):
                            continue
                        opt_name = options_data[opt_idx]['name']
                        pov = value_map.get((opt_name, combo_val))
                        if pov:
                            variant.option_values.add(pov)

                    created_variants.append(variant)

                if created_variants:
                    defaults = [v for v in created_variants if v.is_default]
                    if len(defaults) > 1:
                        for v in defaults[1:]:
                            v.is_default = False
                            v.save(update_fields=['is_default'])
                    elif not defaults:
                        created_variants[0].is_default = True
                        created_variants[0].save(update_fields=['is_default'])

        except IntegrityError as e:
            return _integrity_error_response(e)

        return Response({
            'product_id': product.id,
            'has_variants': product.has_variants,
            'options_count': product.options.count(),
            'variants_count': len(created_variants),
        }, status=status.HTTP_201_CREATED)

    # ------------------------------------------------------------
    # ACTIONS : AJOUT DE STOCK
    # ------------------------------------------------------------
    @action(detail=False, methods=['post'],
            permission_classes=[permissions.IsAuthenticated, IsGestionnaire])
    def add_stock_manual(self, request):
        serializer = ManualStockAddSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data

        try:
            product = Product.objects.get(id=data['product_id'])
            warehouse = Warehouse.objects.get(id=data['warehouse_id'])
            variant = None
            if data.get('variant_id'):
                variant = ProductVariant.objects.get(
                    id=data['variant_id'], product=product)

            with transaction.atomic():
                lot_number = data.get('lot_number')
                batch_number = data.get('batch_number', '')

                lookup = {
                    'product': product,
                    'warehouse': warehouse,
                    'variant': variant,
                    'lot_number': lot_number,
                }
                defaults = {
                    'batch_number': batch_number,
                    'initial_quantity': data['quantity'],
                    'current_quantity': data['quantity'],
                    'reserved_quantity': 0,
                    'unit': product.unit,
                    'expiry_date': data.get('expiry_date'),
                    'manufacturing_date': data.get('manufacturing_date'),
                    'purchase_price': data.get(
                        'purchase_price',
                        variant.effective_purchase_price if variant
                        else product.purchase_price),
                    'selling_price': data.get(
                        'selling_price',
                        variant.effective_selling_price if variant
                        else product.selling_price),
                    'notes': data.get('notes', ''),
                    'status': 'good',
                    'created_by': request.user,
                }
                lot, created = Lot.objects.get_or_create(
                    **lookup, defaults=defaults)

                if not created:
                    lot.current_quantity += data['quantity']
                    lot.notes = (
                        (lot.notes or '') +
                        f"\n[{timezone.now().strftime('%Y-%m-%d %H:%M')}] "
                        f"Ajout de {data['quantity']} unités")
                    lot.save()

                stock, _ = Stock.objects.get_or_create(
                    product=product,
                    warehouse=warehouse,
                    variant=variant,
                )
                stock.update_quantity()

                movement = StockMovement.objects.create(
                    product=product,
                    lot=lot,
                    variant=variant,
                    to_warehouse=warehouse,
                    movement_type='purchase_in',
                    quantity=data['quantity'],
                    previous_quantity=lot.current_quantity - data['quantity'],
                    new_quantity=lot.current_quantity,
                    reason=data.get('reason', 'Ajout manuel de stock'),
                    notes=f"Lot: {lot_number} | {data.get('notes', '')} | "
                    f"Ajouté par {request.user.username}",
                    reference_type='manual_add',
                    reference_number=(
                        f"MAN-{timezone.now().strftime('%Y%m%d%H%M%S')}"),
                    created_by=request.user)

                product.update_status()

                return Response({
                    'success': True,
                    'message': f"{data['quantity']} unités ajoutées au stock de {product.name}",
                    'lot': {
                        'id': lot.id,
                        'lot_number': lot.lot_number,
                        'current_quantity': lot.current_quantity,
                        'expiry_date': lot.expiry_date,
                        'created': created,
                    },
                    'stock': {
                        'quantity': stock.quantity,
                        'available_quantity': stock.available_quantity,
                    },
                    'movement': {
                        'id': movement.id,
                        'type': movement.movement_type,
                        'quantity': movement.quantity,
                    }
                }, status=status.HTTP_201_CREATED)

        except Product.DoesNotExist:
            return Response({"error": "Produit non trouvé"},
                            status=status.HTTP_404_NOT_FOUND)
        except Warehouse.DoesNotExist:
            return Response({"error": "Entrepôt non trouvé"},
                            status=status.HTTP_404_NOT_FOUND)
        except ProductVariant.DoesNotExist:
            return Response({"error": "Variante non trouvée"},
                            status=status.HTTP_404_NOT_FOUND)
        except IntegrityError as e:
            return _integrity_error_response(e)
        except Exception as e:
            return Response({"error": str(e)},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=True, methods=['post'],
            permission_classes=[permissions.IsAuthenticated, IsGestionnaire])
    def add_stock(self, request, pk=None):
        product = self.get_object()
        warehouse_id = request.data.get('warehouse_id')
        quantity = request.data.get('quantity')
        variant_id = request.data.get('variant_id')
        lot_number = request.data.get('lot_number')
        expiry_date = request.data.get('expiry_date')
        notes = request.data.get('notes', '')

        if not warehouse_id:
            return Response({"error": "L'entrepôt est requis"},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            quantity = int(quantity)
            if quantity <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return Response({"error": "La quantité doit être un nombre positif"},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            warehouse = Warehouse.objects.get(id=warehouse_id)
        except Warehouse.DoesNotExist:
            return Response({"error": "Entrepôt non trouvé"},
                            status=status.HTTP_404_NOT_FOUND)

        variant = None
        if variant_id:
            try:
                variant = ProductVariant.objects.get(
                    id=variant_id, product=product)
            except ProductVariant.DoesNotExist:
                return Response({"error": "Variante non trouvée"},
                                status=status.HTTP_404_NOT_FOUND)
        elif product.has_variants:
            return Response(
                {"error": "Ce produit a des variantes, variant_id est requis."},
                status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                if not lot_number:
                    suffix = f"-{variant_id}" if variant_id else f"-{product.id}"
                    lot_number = (
                        f"MAN-{timezone.now().strftime('%Y%m%d%H%M%S')}{suffix}")

                lot = Lot.objects.create(
                    product=product,
                    warehouse=warehouse,
                    variant=variant,
                    lot_number=lot_number,
                    initial_quantity=quantity,
                    current_quantity=quantity,
                    unit=product.unit,
                    expiry_date=expiry_date if expiry_date else None,
                    purchase_price=(variant.effective_purchase_price if variant
                                    else product.purchase_price),
                    selling_price=(variant.effective_selling_price if variant
                                   else product.selling_price),
                    notes=notes,
                    status='good',
                    created_by=request.user)

                stock, _ = Stock.objects.get_or_create(
                    product=product, warehouse=warehouse, variant=variant)
                stock.update_quantity()

                StockMovement.objects.create(
                    product=product,
                    lot=lot,
                    variant=variant,
                    to_warehouse=warehouse,
                    movement_type='purchase_in',
                    quantity=quantity,
                    reason='Ajout manuel de stock',
                    notes=notes,
                    reference_type='manual_add',
                    created_by=request.user)

                product.update_status()

        except IntegrityError as e:
            return _integrity_error_response(e)

        return Response({
            'success': True,
            'message': f"{quantity} unités ajoutées au stock de {product.name}",
            'lot': {
                'id': lot.id,
                'lot_number': lot.lot_number,
                'current_quantity': lot.current_quantity,
            },
            'stock': {
                'quantity': stock.quantity,
                'available_quantity': stock.available_quantity,
            }
        }, status=status.HTTP_201_CREATED)


# ============================================================
# WAREHOUSE VIEWSET
# ============================================================
class WarehouseViewSet(viewsets.ModelViewSet):
    queryset = Warehouse.objects.all()
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = LargePagination

    def get_serializer_class(self):
        if self.action == 'list':
            return WarehouseListSerializer
        return WarehouseSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        active = self.request.query_params.get('active')
        if active == 'true':
            queryset = queryset.filter(is_active=True)
        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) | Q(code__icontains=search))
        return queryset

    @action(detail=True, methods=['get'])
    def stocks(self, request, pk=None):
        warehouse = self.get_object()
        stocks = (warehouse.stocks
                  .select_related('product', 'product__category',
                                  'product__unit', 'variant')
                  .order_by('product__name'))
        serializer = StockSerializer(stocks, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['get'])
    def lots(self, request, pk=None):
        warehouse = self.get_object()
        lots = (warehouse.lots
                .select_related('product', 'warehouse', 'unit', 'variant')
                .order_by('expiry_date'))
        serializer = LotListSerializer(lots, many=True)
        return Response(serializer.data)


# ============================================================
# LOT VIEWSET
# ============================================================
class LotViewSet(viewsets.ModelViewSet):
    queryset = Lot.objects.all()
    permission_classes = [permissions.IsAuthenticated, IsMagasinier]
    pagination_class = LotPagination

    def get_serializer_class(self):
        if self.action == 'list':
            return LotListSerializer
        elif self.action in ['create', 'update', 'partial_update']:
            return LotWriteSerializer
        return LotDetailSerializer

    def get_queryset(self):
        queryset = (Lot.objects
                    .select_related('product', 'warehouse', 'unit',
                                    'variant', 'created_by')
                    .order_by('expiry_date', 'created_at'))

        product_id = self.request.query_params.get('product')
        if product_id:
            queryset = queryset.filter(product_id=product_id)
        variant_id = self.request.query_params.get('variant')
        if variant_id:
            queryset = queryset.filter(variant_id=variant_id)
        warehouse_id = self.request.query_params.get('warehouse')
        if warehouse_id:
            queryset = queryset.filter(warehouse_id=warehouse_id)
        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        expiring = self.request.query_params.get('expiring')
        if expiring == 'true':
            alert_date = date.today() + timedelta(days=30)
            queryset = queryset.filter(
                expiry_date__lte=alert_date,
                expiry_date__gte=date.today(),
                current_quantity__gt=0)
        expired = self.request.query_params.get('expired')
        if expired == 'true':
            queryset = queryset.filter(expiry_date__lt=date.today())
        available = self.request.query_params.get('available')
        if available == 'true':
            queryset = queryset.filter(
                current_quantity__gt=0, is_blocked=False).exclude(status='expired')
        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(lot_number__icontains=search) |
                Q(batch_number__icontains=search) |
                Q(product__name__icontains=search) |
                Q(product__code__icontains=search) |
                Q(variant__sku__icontains=search))
        return queryset

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    @action(detail=True, methods=['post'])
    def reserve(self, request, pk=None):
        lot = self.get_object()
        quantity = request.data.get('quantity', 0)
        if quantity <= 0:
            return Response({"error": "La quantité doit être supérieure à 0"},
                            status=status.HTTP_400_BAD_REQUEST)
        if lot.reserve(quantity):
            return Response({
                "message": f"{quantity} unités réservées",
                "available_quantity": lot.available_quantity})
        return Response({"error": "Stock insuffisant"},
                        status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'])
    def consume(self, request, pk=None):
        lot = self.get_object()
        quantity = request.data.get('quantity', 0)
        reason = request.data.get('reason', '')
        if quantity <= 0:
            return Response({"error": "La quantité doit être supérieure à 0"},
                            status=status.HTTP_400_BAD_REQUEST)
        if lot.consume(quantity):
            StockMovement.objects.create(
                product=lot.product,
                lot=lot,
                variant=lot.variant,
                from_warehouse=lot.warehouse,
                movement_type='sale_out',
                quantity=quantity,
                reason=reason,
                created_by=request.user)
            return Response({
                "message": f"{quantity} unités consommées",
                "current_quantity": lot.current_quantity})
        return Response({"error": "Stock insuffisant"},
                        status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'])
    def block(self, request, pk=None):
        lot = self.get_object()
        reason = request.data.get('reason', '')
        lot.block(reason)
        return Response({"message": "Lot bloqué", "status": lot.status})

    @action(detail=True, methods=['post'])
    def unblock(self, request, pk=None):
        lot = self.get_object()
        lot.unblock()
        return Response({"message": "Lot débloqué", "status": lot.status})


# ============================================================
# STOCK VIEWSET
# ============================================================
class StockViewSet(viewsets.ModelViewSet):
    queryset = Stock.objects.all()
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = StockPagination

    def get_serializer_class(self):
        if self.action == 'list':
            return StockSerializer
        return StockDetailSerializer

    def get_queryset(self):
        queryset = (
            Stock.objects
            .select_related(
                'product', 'product__category', 'product__unit',
                'warehouse', 'variant',
            )
            .prefetch_related('variant__option_values__option')
            .order_by('product__name', 'variant__sku')
        )

        product_id = self.request.query_params.get('product')
        if product_id:
            queryset = queryset.filter(product_id=product_id)
        variant_id = self.request.query_params.get('variant')
        if variant_id:
            queryset = queryset.filter(variant_id=variant_id)
        variant_sku = self.request.query_params.get('variant_sku')
        if variant_sku:
            queryset = queryset.filter(variant__sku__iexact=variant_sku)
        has_variant = self.request.query_params.get('has_variant')
        if has_variant == 'true':
            queryset = queryset.filter(variant__isnull=False)
        elif has_variant == 'false':
            queryset = queryset.filter(variant__isnull=True)
        warehouse_id = self.request.query_params.get('warehouse')
        if warehouse_id:
            queryset = queryset.filter(warehouse_id=warehouse_id)
        if self.request.query_params.get('low_stock') == 'true':
            queryset = queryset.annotate(
                min_calc=Coalesce('min_stock_override', 'product__min_stock')
            ).filter(quantity__lte=F('min_calc'), quantity__gt=0)
        if self.request.query_params.get('out_of_stock') == 'true':
            queryset = queryset.filter(quantity=0)
        if self.request.query_params.get('over_stock') == 'true':
            queryset = queryset.annotate(
                max_calc=Coalesce('max_stock_override', 'product__max_stock')
            ).filter(quantity__gte=F('max_calc'), max_calc__gt=0)
        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(product__name__icontains=search) |
                Q(product__code__icontains=search) |
                Q(product__barcode__icontains=search) |
                Q(variant__sku__icontains=search) |
                Q(variant__barcode__icontains=search) |
                Q(variant__option_values__value__icontains=search)
            ).distinct()

        return queryset


# ============================================================
# STOCK MOVEMENT VIEWSET
# ============================================================
class StockMovementViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = StockMovement.objects.all()
    serializer_class = StockMovementSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = MovementPagination

    def get_queryset(self):
        queryset = (StockMovement.objects
                    .select_related(
                        'product', 'product__category', 'product__unit',
                        'lot', 'lot__warehouse',
                        'variant',
                        'from_warehouse', 'to_warehouse', 'created_by')
                    .order_by('-created_at'))

        product_id = self.request.query_params.get('product')
        if product_id:
            queryset = queryset.filter(product_id=product_id)
        variant_id = self.request.query_params.get('variant')
        if variant_id:
            queryset = queryset.filter(variant_id=variant_id)
        lot_id = self.request.query_params.get('lot')
        if lot_id:
            queryset = queryset.filter(lot_id=lot_id)
        movement_type = self.request.query_params.get('type')
        if movement_type:
            type_list = [t.strip()
                         for t in movement_type.split(',') if t.strip()]
            if type_list:
                queryset = queryset.filter(movement_type__in=type_list)
        warehouse_id = self.request.query_params.get('warehouse')
        if warehouse_id:
            queryset = queryset.filter(
                Q(from_warehouse_id=warehouse_id) |
                Q(to_warehouse_id=warehouse_id))
        reference_type = self.request.query_params.get('reference_type')
        if reference_type:
            queryset = queryset.filter(reference_type=reference_type)
        reference_id = self.request.query_params.get('reference_id')
        if reference_id:
            queryset = queryset.filter(reference_id=reference_id)
        date_from = self.request.query_params.get('date_from')
        if date_from:
            try:
                date_start = dt.datetime.strptime(date_from, '%Y-%m-%d')
                queryset = queryset.filter(created_at__gte=date_start)
            except ValueError:
                pass
        date_to = self.request.query_params.get('date_to')
        if date_to:
            try:
                date_end = dt.datetime.strptime(date_to, '%Y-%m-%d')
                date_end = date_end.replace(hour=23, minute=59, second=59)
                queryset = queryset.filter(created_at__lte=date_end)
            except ValueError:
                pass
        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(product__name__icontains=search) |
                Q(product__code__icontains=search) |
                Q(variant__sku__icontains=search) |
                Q(lot__lot_number__icontains=search) |
                Q(reference_number__icontains=search)
            )
        return queryset

    @action(detail=False, methods=['post'],
            permission_classes=[permissions.IsAuthenticated, IsGestionnaire])
    def create_movement(self, request):
        """POST /movements/create_movement/"""
        serializer = StockMovementCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            with transaction.atomic():
                lot = data.get('lot')
                if lot and data['movement_type'] in (
                        'sale_out', 'transfer_out', 'adjustment_minus',
                        'expired_out', 'damaged_out'):
                    if not lot.consume(data['quantity']):
                        return Response(
                            {"error": "Stock insuffisant sur le lot."},
                            status=status.HTTP_400_BAD_REQUEST)
                movement = serializer.save(created_by=request.user)
        except IntegrityError as e:
            return _integrity_error_response(e)
        return Response(
            StockMovementSerializer(movement).data,
            status=status.HTTP_201_CREATED)


# ============================================================
# EXPIRY ALERT VIEWSET
# ============================================================
class ExpiryAlertViewSet(viewsets.ModelViewSet):
    queryset = ExpiryAlert.objects.all()
    serializer_class = ExpiryAlertSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = LargePagination

    def get_queryset(self):
        queryset = ExpiryAlert.objects.select_related(
            'lot', 'lot__product', 'lot__variant',
            'product', 'warehouse'
        ).order_by('-created_at')

        severity = self.request.query_params.get('severity')
        if severity:
            queryset = queryset.filter(severity=severity)
        is_read = self.request.query_params.get('is_read')
        if is_read in ('true', 'false'):
            queryset = queryset.filter(is_read=(is_read == 'true'))
        is_processed = self.request.query_params.get('is_processed')
        if is_processed in ('true', 'false'):
            queryset = queryset.filter(is_processed=(is_processed == 'true'))
        warehouse_id = self.request.query_params.get('warehouse')
        if warehouse_id:
            queryset = queryset.filter(warehouse_id=warehouse_id)
        return queryset

    @action(detail=True, methods=['post'])
    def mark_read(self, request, pk=None):
        alert = self.get_object()
        alert.is_read = True
        alert.save(update_fields=['is_read'])
        return Response(ExpiryAlertSerializer(alert).data)

    @action(detail=True, methods=['post'])
    def process(self, request, pk=None):
        alert = self.get_object()
        alert.is_processed = True
        alert.processed_at = timezone.now()
        alert.save(update_fields=['is_processed', 'processed_at'])
        return Response(ExpiryAlertSerializer(alert).data)


# ============================================================
# INVENTORY VIEWSET
# ============================================================
class InventoryViewSet(viewsets.ModelViewSet):
    queryset = Inventory.objects.all()
    permission_classes = [permissions.IsAuthenticated, IsGestionnaire]
    pagination_class = LargePagination

    def get_serializer_class(self):
        if self.action == 'list':
            return InventoryListSerializer
        elif self.action == 'create':
            return InventoryCreateSerializer
        return InventorySerializer

    def get_queryset(self):
        queryset = Inventory.objects.select_related(
            'warehouse', 'created_by'
        ).prefetch_related(
            'lines__product', 'lines__variant', 'lines__lot'
        ).order_by('-created_at')

        warehouse_id = self.request.query_params.get('warehouse')
        if warehouse_id:
            queryset = queryset.filter(warehouse_id=warehouse_id)
        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) | Q(description__icontains=search))
        return queryset

    def perform_create(self, serializer):
        inventory = serializer.save(created_by=self.request.user)

        # Génération automatique des lignes depuis les lots en stock
        lots = (Lot.objects
                .filter(warehouse=inventory.warehouse,
                        current_quantity__gt=0)
                .select_related('product', 'variant'))
        total_expected = Decimal('0')
        for lot in lots:
            expected_value = Decimal(lot.current_quantity) * lot.purchase_price
            total_expected += expected_value
            InventoryLine.objects.create(
                inventory=inventory,
                product=lot.product,
                variant=lot.variant,
                lot=lot,
                expected_quantity=lot.current_quantity,
                actual_quantity=None,
                expected_value=expected_value,
                actual_value=None,
            )

        inventory.total_expected_value = total_expected
        inventory.save(update_fields=['total_expected_value'])

    @action(detail=True, methods=['post'])
    def validate(self, request, pk=None):
        inventory = self.get_object()
        if inventory.status == 'validated':
            return Response({"error": "Inventaire déjà validé."},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                total_actual = Decimal('0')
                total_diff = Decimal('0')

                for line in inventory.lines.select_related('lot', 'product').all():
                    if line.actual_quantity is None:
                        continue
                    diff = line.actual_quantity - line.expected_quantity
                    line.actual_value = (Decimal(line.actual_quantity)
                                         * (line.lot.purchase_price
                                            if line.lot
                                            else line.product.purchase_price))
                    line.value_difference = line.actual_value - \
                        (line.expected_value or Decimal('0'))
                    line.save(update_fields=[
                              'actual_value', 'value_difference'])

                    total_actual += line.actual_value
                    total_diff += line.value_difference

                    if diff != 0 and line.lot:
                        # Ajuster le lot
                        line.lot.current_quantity = line.actual_quantity
                        line.lot.save(update_fields=['current_quantity'])

                        StockMovement.objects.create(
                            product=line.product,
                            lot=line.lot,
                            variant=line.variant,
                            from_warehouse=inventory.warehouse if diff < 0 else None,
                            to_warehouse=inventory.warehouse if diff > 0 else None,
                            movement_type=('adjustment_plus' if diff > 0
                                           else 'adjustment_minus'),
                            quantity=abs(diff),
                            reference_type='inventory',
                            reference_id=inventory.id,
                            reason=f"Ajustement inventaire {inventory.name}",
                            created_by=request.user)
                    elif diff != 0 and not line.lot:
                        # Pas de lot → créer un mouvement sans lot
                        stock, _ = Stock.objects.get_or_create(
                            product=line.product,
                            warehouse=inventory.warehouse,
                            variant=line.variant,
                        )
                        stock.update_quantity()

                inventory.total_actual_value = total_actual
                inventory.total_difference = total_diff
                inventory.status = 'validated'
                inventory.end_date = date.today()
                inventory.save(update_fields=[
                    'total_actual_value', 'total_difference',
                    'status', 'end_date'])

        except Exception as e:
            return Response({"error": str(e)},
                            status=status.HTTP_400_BAD_REQUEST)

        return Response(InventorySerializer(inventory).data)

    @action(detail=True, methods=['post'], url_path='update-line')
    def update_line(self, request, pk=None):
        inventory = self.get_object()
        line_id = request.data.get('line_id')
        if not line_id:
            return Response({"error": "line_id requis."},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            line = inventory.lines.get(id=line_id)
        except InventoryLine.DoesNotExist:
            return Response({"error": "Ligne non trouvée."},
                            status=status.HTTP_404_NOT_FOUND)

        serializer = InventoryLineUpdateSerializer(
            line, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(InventoryLineSerializer(line).data)


class InventoryLineViewSet(viewsets.ModelViewSet):
    queryset = InventoryLine.objects.all()
    serializer_class = InventoryLineSerializer
    permission_classes = [permissions.IsAuthenticated, IsGestionnaire]
    pagination_class = LargePagination

    def get_queryset(self):
        queryset = InventoryLine.objects.select_related(
            'inventory', 'product', 'variant', 'lot'
        )
        inventory_id = self.request.query_params.get('inventory')
        if inventory_id:
            queryset = queryset.filter(inventory_id=inventory_id)
        return queryset


# ============================================================
# TRANSFER VIEWSET
# ============================================================
class TransferViewSet(viewsets.ModelViewSet):
    queryset = Transfer.objects.all()
    permission_classes = [permissions.IsAuthenticated, IsGestionnaire]
    pagination_class = LargePagination

    def get_serializer_class(self):
        if self.action == 'create':
            return TransferRequestSerializer
        return TransferSerializer

    def get_queryset(self):
        queryset = Transfer.objects.select_related(
            'from_warehouse', 'to_warehouse', 'created_by', 'validated_by'
        ).prefetch_related(
            'items__product', 'items__variant',
            'items__source_lot', 'items__destination_lot'
        ).order_by('-created_at')

        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        warehouse_id = self.request.query_params.get('warehouse')
        if warehouse_id:
            queryset = queryset.filter(
                Q(from_warehouse_id=warehouse_id) |
                Q(to_warehouse_id=warehouse_id))
        return queryset

    def create(self, request, *args, **kwargs):
        serializer = TransferRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            with transaction.atomic():
                from_wh = Warehouse.objects.get(id=data['from_warehouse_id'])
                to_wh = Warehouse.objects.get(id=data['to_warehouse_id'])

                transfer = Transfer.objects.create(
                    from_warehouse=from_wh,
                    to_warehouse=to_wh,
                    reason=data.get('reason', ''),
                    notes=data.get('notes', ''),
                    status='pending',
                    created_by=request.user,
                )

                for item in data['items']:
                    product = Product.objects.get(id=item['product_id'])
                    variant = None
                    if item.get('variant_id'):
                        variant = ProductVariant.objects.get(
                            id=item['variant_id'], product=product)
                    TransferItem.objects.create(
                        transfer=transfer,
                        product=product,
                        variant=variant,
                        quantity=item['quantity'],
                    )

        except IntegrityError as e:
            return _integrity_error_response(e)

        return Response(
            TransferSerializer(transfer).data,
            status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def validate(self, request, pk=None):
        transfer = self.get_object()
        if transfer.status == 'validated':
            return Response({"error": "Transfert déjà validé."},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                movements_result = []
                for item in transfer.items.select_related('product', 'variant').all():
                    product = item.product
                    variant = item.variant
                    quantity_to_transfer = item.quantity

                    # Consommer FIFO depuis les lots de l'entrepôt source
                    source_lots = (Lot.objects
                                   .filter(product=product,
                                           variant=variant,
                                           warehouse=transfer.from_warehouse,
                                           current_quantity__gt=0,
                                           is_blocked=False)
                                   .exclude(status='expired')
                                   .order_by('expiry_date', 'created_at'))

                    lots_used = []
                    remaining = quantity_to_transfer
                    for lot in source_lots:
                        if remaining <= 0:
                            break
                        take = min(remaining, lot.available_quantity)
                        if take <= 0:
                            continue
                        lot.consume(take)
                        lots_used.append({
                            'source_lot': lot.lot_number,
                            'quantity': take,
                        })
                        remaining -= take

                    if remaining > 0:
                        raise ValueError(
                            f"Stock insuffisant pour {product.name}"
                            + (f" ({variant.sku})" if variant else "")
                            + f". Manquant: {remaining}")

                    # Créer un lot dans l'entrepôt destination
                    if lots_used:
                        total_price = sum(
                            Decimal(l['quantity']) * product.purchase_price
                            for l in lots_used)
                        avg_price = total_price / Decimal(quantity_to_transfer)

                        dest_lot = Lot.objects.create(
                            product=product,
                            variant=variant,
                            warehouse=transfer.to_warehouse,
                            lot_number=f"TR-{transfer.id}-{item.id}",
                            initial_quantity=quantity_to_transfer,
                            current_quantity=quantity_to_transfer,
                            unit=product.unit,
                            purchase_price=avg_price,
                            selling_price=(variant.effective_selling_price
                                           if variant else product.selling_price),
                            status='good',
                            created_by=request.user,
                        )
                        item.source_lot_id = None
                        item.destination_lot = dest_lot
                        item.save(update_fields=['destination_lot'])

                    stock_dest, _ = Stock.objects.get_or_create(
                        product=product,
                        warehouse=transfer.to_warehouse,
                        variant=variant)
                    stock_dest.update_quantity()

                    StockMovement.objects.create(
                        product=product,
                        variant=variant,
                        from_warehouse=transfer.from_warehouse,
                        to_warehouse=transfer.to_warehouse,
                        movement_type='transfer_out',
                        quantity=quantity_to_transfer,
                        reference_type='transfer',
                        reference_id=transfer.id,
                        reference_number=transfer.reference_number,
                        reason=f"Transfert {transfer.reference_number}",
                        created_by=request.user)

                    movements_result.append({
                        'product': f"{product.code} - {product.name}",
                        'quantity': quantity_to_transfer,
                        'from_warehouse': transfer.from_warehouse.name,
                        'to_warehouse': transfer.to_warehouse.name,
                        'lots_used': lots_used,
                    })

                transfer.status = 'validated'
                transfer.validated_at = timezone.now()
                transfer.validated_by = request.user
                transfer.save(update_fields=[
                    'status', 'validated_at', 'validated_by'])

        except ValueError as e:
            return Response({"error": str(e)},
                            status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError as e:
            return _integrity_error_response(e)

        return Response({
            'message': f"Transfert {transfer.reference_number} validé.",
            'movements': movements_result,
        }, status=status.HTTP_200_OK)


# ============================================================
# DASHBOARD STATS VIEWSET
# ============================================================
class DashboardStatsViewSet(viewsets.ViewSet):
    permission_classes = [permissions.IsAuthenticated]

    def list(self, request):
        """GET /dashboard-stats/"""
        total_products = Product.objects.filter(status='active').count()
        total_warehouses = Warehouse.objects.filter(is_active=True).count()

        # Valeur totale du stock (via Subquery pour éviter cross product)
        stock_total_sq = (
            Stock.objects
            .values('product')
            .annotate(total=Sum('quantity'))
            .values('total')
        )
        total_stock_value = Stock.objects.aggregate(
            total_value=Sum(F('quantity') * F('product__purchase_price'))
        )['total_value'] or Decimal('0')

        low_stock_count = (Product.objects
                           .filter(min_stock__gt=0)
                           .annotate(
                               current_stock_annotated=Coalesce(
                                   Subquery(_stock_total_subquery()), 0)
                           )
                           .filter(current_stock_annotated__lte=F('min_stock'))
                           .count())

        out_of_stock_count = (Product.objects
                              .annotate(
                                  current_stock_annotated=Coalesce(
                                      Subquery(_stock_total_subquery()), 0)
                              )
                              .filter(current_stock_annotated=0)
                              .count())

        expiring_lots_count = Lot.objects.filter(
            expiry_date__lte=date.today() + timedelta(days=30),
            expiry_date__gte=date.today(),
            current_quantity__gt=0).count()

        expired_lots_count = Lot.objects.filter(
            expiry_date__lt=date.today(),
            current_quantity__gt=0).count()

        return Response({
            'total_products': total_products,
            'total_warehouses': total_warehouses,
            'total_stock_value': float(total_stock_value),
            'low_stock_count': low_stock_count,
            'out_of_stock_count': out_of_stock_count,
            'expiring_lots_count': expiring_lots_count,
            'expired_lots_count': expired_lots_count,
        })
