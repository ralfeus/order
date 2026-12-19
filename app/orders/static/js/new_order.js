const g_dictionaries_loaded = $.Deferred();
g_dictionaries_loaded.inc_counter = function(increment=1) {
    if (!g_dictionaries_loaded.counter) {
        g_dictionaries_loaded.counter = 0;
    }
    g_dictionaries_loaded.counter += increment;
};
g_dictionaries_loaded.dec_counter = function(increment=1) {
    if (!g_dictionaries_loaded.counter) {
        throw "Can't use decrement before conter is set";
    }
    g_dictionaries_loaded.counter -= increment;
    if (!g_dictionaries_loaded.counter) {
        g_dictionaries_loaded.resolve();
    }
};

const box_weights = {
    30000: 2200,
    20000: 1900,
    15000: 1400,
    10000: 1000,
    5000: 500,
    2000: 250
};

var g_box_weight = 0;
var g_cart = {};
var g_order = {params: {shipping: {}}};
var g_products;
var g_shipping_methods;
var g_selected_shipping_method;
var g_shipping_rates;
var g_total_local_shipping = 0;
var g_total_weight = 0;

var itemsCount = {};
var currencyRates = {};
var users = 1;

var subtotal_base = 0;

var subcustomerTemplate;
var itemTemplate;

document.addEventListener('DOMContentLoaded', function() {
    function adjustTableForMobile() {
        const width = window.innerWidth;
        const table = document.querySelector('#userItems0 table');
        
        if (table) {
            if (width <= 992) {
                table.classList.add('table-responsive-custom');
            } else {
                table.classList.remove('table-responsive-custom');
            }
        }
    }

    function toggleStickyHeader() {
        const header = document.querySelector('.main-header');
        if (!header) return;

        const headerHeight = header.offsetHeight;
        const screenHeight = window.innerHeight;

        if (headerHeight <= screenHeight / 2) {
            header.classList.add('is-sticky');
        } else {
            header.classList.remove('is-sticky');
        }
    }
    
    // Initial adjustments
    adjustTableForMobile();
    toggleStickyHeader();
    
    // Adjust on resize
    window.addEventListener('resize', function() {
        adjustTableForMobile();
        toggleStickyHeader();
    });
});

async function show_disclaimer() {
    var res = await fetch('/api/v1/user/disclaimer_consent');
    var data = await res.json();
    if (!data.text || data.permanent_consent) {
        return;
    }
    var bodyHtml =
        '<div style="max-height:300px;overflow-y:auto;white-space:pre-line;">' + data.text + '</div>' +
        '<div class="mt-3"><label><input type="checkbox" id="disclaimer-accept"> ' +
        'I have read, understood and accepted those terms</label></div>' +
        '<div class="mt-2"><label><input type="checkbox" id="disclaimer-permanent"> ' +
        'I accept these terms for all future orders</label></div>';
    modal('Disclaimer', bodyHtml, 'info');
    $('.modal-footer').html(
        '<button type="button" id="btn-disclaimer-close" class="btn btn-secondary" ' +
        'data-bs-dismiss="modal" disabled>Close</button>'
    );
    $('#disclaimer-accept').on('change', function() {
        $('#btn-disclaimer-close').prop('disabled', !this.checked);
    });
    $('#disclaimer-permanent').on('change', function() {
        if (this.checked) {
            fetch('/api/v1/user/disclaimer_consent', {method: 'POST'});
        }
    });
}

$(document).ready(function() {
    show_disclaimer();
    itemTemplate = $('#userItems0_0')[0].outerHTML;
    subcustomerTemplate = $('.subcustomer-card')[0].outerHTML;

    $(document).on("click", "[id^=add_userItems]", (event) => add_product_row(event.target.id));
    $('#add_user').on('click', add_subcustomer_node);
    $('#import_order').on('click', () => {$('#excel').trigger('click')});
    $('#submit').on('click', submit_changes);
    $('#save_draft').on('click', save_order_draft);
    $('.common-purchase-date')
        .datepicker({
            format: 'yyyy-mm-dd',
            weekStart: 1,
            todayHighlight: true,
            autoclose: true,
            daysOfWeekDisabled: [0]
        })
        .on('change', event => {
            if (event.target.value) {
                $('.subcustomer-buyout-date').val($('.common-purchase-date').val());
            }
        });
    $('.subcustomer-buyout-date')
        .datepicker({
            format: 'yyyy-mm-dd',
            weekStart: 1,
            todayHighlight: true,
            autoclose: true,
            daysOfWeekDisabled: [0]
        })
        .on('change', () => {
            $('.common-purchase-date').val('');
        });
    $('#attached_orders')
        .select2({
            ajax: {
                url: '/api/v1/order?to_attach',
                processResults: data => {
                    var r = {
                        results: data.map(i => { return {id: i.id, text: i.id };})
                    };
                    return r; 
                }
            }
        })
        .on('change', () => { update_total_weight(Object.entries(g_cart)) });

    load_dictionaries();
    // Bound right away so codes typed while dictionaries load aren't lost.
    // get_product() waits for the dictionaries itself
    product_code_autocomplete($('.item-code'));
    product_quantity_change($('input.item-quantity'));
    set_comment_size_limit();
});

function set_comment_size_limit() {
    $('#comment').maxlength([{
        alwaysShow: true,
        placement: 'bottom-right-inside'
    }]);
}

function add_product_row(idString) {
    var id = idString.substring(13)
    if (isNaN(itemsCount[id])) {
        itemsCount[id] = 1;
    } 
    var html = itemTemplate
        .replace(/userItems0_0/g, 'userItems' + id + '_' + itemsCount[id])
    $('#userItemsList' + id).append(html);
    product_code_autocomplete($('.item-code'));
    product_quantity_change($('input.item-quantity'));
    itemsCount[id]++; 
    window.scrollTo(0,document.body.scrollHeight);
}

function add_subcustomer(subcustomer) {
    var subcustomer_node = add_subcustomer_node();
    $('.subcustomer-identity', subcustomer_node)
        .val(subcustomer)
        .trigger('change');
    return subcustomer_node;
}

function add_subcustomer_node() {
    var html = subcustomerTemplate
        .replace(/userItems([A-Za-z]*)0/g, 'userItems$1' + users)
        .replace(/identity0/g, "identity" + users)
        .replace(/(\w)\[0\]/g, '$1[' + users + ']');
    var node = $(html)
    $('div#accordion').append(node);
    $('.subcustomer-buyout-date').datepicker({
	format: 'yyyy-mm-dd',
	todayHighlight: true,
        autoclose: true
    });
    product_code_autocomplete($('.item-code'));
    product_quantity_change($('input.item-quantity'));
    users++;
    window.scrollTo(0,document.body.scrollHeight);
    return node;
}

function clear_form() {
    g_cart = {};
    itemsCount = {};
    users = 1;
    subtotal_base = 0;
    g_total_weight = 0;

    $('.subcustomer-card').remove();
    add_subcustomer_node();
    $('#attached_orders').val('');
    //$('div#accordion').append(subcustomerTemplate);
    //product_code_autocomplete($('.item-code'));
    //product_quantity_change($('input.item-quantity'));
}

function country_changed() {
    update_all_totals();
}

function delete_subcustomer(target) {
    var userId = $(target).parent().parent().attr('id').substr(15);
        for (product in g_cart) {
            if (product.match(new RegExp('userItems' + userId + '_\\d+'))) {
                delete g_cart[product];
            }
        }
        $(target).parent().parent().parent().remove();
        update_total_local_shipping();
        update_all_totals();
}

function delete_product(target) {
    var userItemId = target.id.substr(4);
    if(!userItemId.match(/userItems\d+_0/)) {
        delete g_cart[userItemId];
        update_subcustomer_local_shipping(target);
        $(target).parent().parent().remove();
    }
}

// Product objects come from product list (id, key, vendor) or
// from order products (product_id, product_key, product_vendor)
function product_code(product) {
    return product.product_id || product.id;
}

function product_key(product) {
    return product.key || product.product_key;
}

function product_vendor(product) {
    return product.vendor || product.product_vendor;
}

// Product code without leading zeros
function strip_code(code) {
    return String(code).replace(/^0+/, '');
}

function product_label(product) {
    return '(' + product_vendor(product) + ') ' + (product.name_english == null
        ? product.name
        : product.name_english + " | " + product.name_russian);
}

/**
 * Finds products by typed code. Code may be "<vendor>:<code>".
 * Same code may exist in several vendors
 */
function find_products(code) {
    var vendor = null;
    var separator = code.indexOf(':');
    if (separator > 0 && g_products.some(p => p.vendor == code.substring(0, separator))) {
        vendor = code.substring(0, separator);
        code = code.substring(separator + 1);
    }
    return g_products.filter(p =>
        strip_code(p.id) == strip_code(code) && (vendor === null || p.vendor == vendor));
}

/**
 * Sets product of the row. If several products match the typed code,
 * the one already set in the row is kept or user chooses one
 */
function set_matching_product(product_row, products, batch_load) {
    if (products.length == 1) {
        return update_product(product_row, {...products[0]}, batch_load);
    }
    var current = g_cart[product_row.id];
    var selected = current && products.find(p => product_key(p) == product_key(current));
    if (selected) {
        return update_product(product_row, {...selected}, batch_load);
    }
    show_product_chooser(product_row, products);
}

function show_product_chooser(product_row, products) {
    delete g_cart[product_row.id];
    $('.item-code', product_row)
        .attr('title', 'Several products have this code. Choose one')
        .addClass('is-invalid')
        .removeClass('is-valid');
    $('.item-price', product_row).html('');
    $('.item-points', product_row).html('');
    var chooser = $('<select class="form-control form-control-sm product-chooser">' +
        '<option value="">Choose product...</option></select>');
    products.forEach(p => chooser.append(new Option(product_label(p), product_key(p))));
    chooser.on('change', () => {
        var product = products.find(p => product_key(p) == chooser.val());
        if (product) {
            update_product(product_row, {...product});
        }
    });
    $('.item-name', product_row).empty().append(chooser);
    update_item_subtotal(product_row);
}

async function update_product(product_row, product, batch_load) {
    if (product.product_id) {
        $('.item-code', product_row).val(product.product_id);
    }
    if (!isNaN(product.quantity)) {
        $('input.item-quantity', product_row).val(product.quantity);
    }
    if (product.available) {
        $('.item-code', product_row).attr('title', '');
        $('.item-code', product_row).addClass('is-valid');
        $('.item-code', product_row).removeClass('is-invalid');
    } else {
        $('.item-code', product_row).attr('data-toggle', 'tooltip');
        $('.item-code', product_row).attr('data-delay', '{show:5000, hide: 3000}');
        $('.item-code', product_row).attr('title', 'The product is not available');
        $('.item-code', product_row).addClass('is-invalid');
        $('.item-code', product_row).removeClass('is-valid');
    }
    var color = product.color ? product.color : '#0000FF';
////////////////////////////////////////////////////////    
    $('.item-name', product_row).html(
        "<a href='#' onclick=show_product('" + product_key(product) + "')><font color=\"" + color + "\">" + product_label(product) + "</a>" +
        "</font>");
    $('.item-price', product_row).html(fmtCurr(base_country).format(product.price));
    $('.item-points', product_row).html(product.points);
    g_cart[product_row.id] = product;
    await update_item_subtotal(product_row, batch_load);
}
///////////////////////////////////////////////////
function show_product(key) {
    var product = g_products.filter(p => p.key == key)[0];
    modal(product.label,
    '<img src=' + product.image + ' width="250"; height=250; align="left";>' +    
    'price: ' + fmtCurr(base_country).format(product.price) + '\n'+
    'points: '+product.points+'\n'+
    'available: '+(product.available ? 'available' : 'unavailable')
    );
}
//////////////////////////////////////////////////
function get_countries() {
    var promise = $.Deferred();
    $.ajax({
        url: '/api/v1/country',
        success: function(data) {
            $('#country').html(data.map(c => '<option value="' + c.id + '">' + c.name + '</option>'))
            update_shipping_methods($('#country').val(), 0)
            .then(() => {
                promise.resolve();
            });
        }
    });
    return promise;
}

async function init_currencies() {
    var currencies = await get_currencies();
    for (var currency in currencies) {
        currencyRates[currencies[currency].code] = currencies[currency].rate;
    }
}

async function get_attached_orders_weight() {
    var attached_orders = $('#attached_orders').val();
    var weight = 0;
    for (ao in attached_orders) {   
        weight += (await (await fetch(`/api/v1/order/${attached_orders[ao]}`)).json()).total_weight;
    }
    return weight;
}

function get_product(line_input, batch_load=false) {
    var promise = $.Deferred()
    var product_line = $(line_input).closest('tr')[0];
    g_dictionaries_loaded.then(() => resolve_product(line_input, product_line, batch_load, promise));
    return promise;
}

function resolve_product(line_input, product_line, batch_load, promise) {
    if (line_input.value) {
        var products = find_products(line_input.value);
        if (products.length == 0) {
            $.ajax({
                url: '/api/v1/product/' + encodeURIComponent(line_input.value),
                success: data => {
                    Promise.resolve(set_matching_product(product_line, data, batch_load))
                        .then(() => promise.resolve());
                },
                error: (data) => {
                    // $('.modal-body').text(data.responseText);
                    // $('#modal').modal();
                    modal("Get product error", data.responseText);
                    promise.resolve();
                }
            });
        } else {
            // Resolved only when the product is in the cart, so callers can update totals
            Promise.resolve(set_matching_product(product_line, products, batch_load))
                .then(() => promise.resolve());
        }
    } else {
        $('.item-name', product_line).html('');
        $('.item-price', product_line).html('');
        $('.item-points', product_line).html('');
        delete g_cart[product_line.id];
        update_item_subtotal(product_line);
        promise.resolve();
    }
}

function get_products() {
    var promise = $.Deferred()
    $.ajax({
        url: '/api/v1/product',
        success: function(data) {
            if (data) {
                g_products = data.map(product => ({
                    value: product.id,
                    id: product.id,
                    key: product.key,
                    vendor: product.vendor,
                    product_id: product.id,
                    name: product.name,
                    name_english: product.name_english,
                    name_russian: product.name_russian,
                    label: product_label(product),
                    price: product.price,
                    points: product.points,
                    separate_shipping: product.separate_shipping,
                    available: product.available,
                    weight: product.weight,
                    color: product.color,
                    image: product.image
                }));
            }
            promise.resolve();
        }
    })
    return promise;
}

/**
 * Gets shipping cost for chosen country and weight
 * @param {number} totalWeight - total parcel weight
 */
function get_shipping_cost(shipping_method, weight) {
    if (weight == 0) {
        update_shipping_cost(0);
    } else {
        update_shipping_cost(g_shipping_rates[shipping_method]);
    }
}

function update_shipping_methods(country, weight) {
    wait_show();
    var promise = $.Deferred();
    $.ajax({
        url: `/api/v1/shipping/${country}/${weight}`,
        data: 'products=' +
            Object.entries(g_cart)
                .map(e => product_key(e[1]) || product_code(e[1]))
                .filter((value, index, self) => self.indexOf(value) === index),
        complete: () => {
            wait_hide();
        },
        success: (data, _status, xhr) => {
            g_shipping_methods = data;
            var shipping_options, selected_shipping_method_name;
            if ($('#shipping').val()) {
                g_selected_shipping_method = $('#shipping').val();
                shipping_options = $('#shipping')[0].options;
                selected_shipping_method_name = shipping_options[shipping_options.selectedIndex].text;
            }
            $('#shipping').html(data.map(e => {
                var label = e.disabled_reason ? e.name + ' — ' + e.disabled_reason : e.name;
                var disabled = e.disabled_reason ? ' disabled' : '';
                return '<option value="' + e.id + '"' + disabled +
                    ' data-notification="' + (e.notification || '') + '"' +
                    ' data-disabled-reason="' + (e.disabled_reason || '') + '">' +
                    label + '</option>';
            }));
            var availableMethods = data.filter(i => !i.disabled_reason).map(i => i.id);
            if (data.map(i => i.id).includes(parseInt(g_selected_shipping_method))) {
                if (availableMethods.includes(parseInt(g_selected_shipping_method))) {
                    $('#shipping').val(g_selected_shipping_method);
                } else {
                    // Previously selected method is now disabled — show why
                    var prev = data.find(i => i.id == parseInt(g_selected_shipping_method));
                    modal("Shipping method is not available",
                        "The shipping method '" + selected_shipping_method_name + "'\n" +
                        "is not available: " + (prev ? prev.disabled_reason : "unknown reason")
                    );
                    if (availableMethods.length > 0) {
                        $('#shipping').val(availableMethods[0]);
                    }
                }
            } else if (g_selected_shipping_method) {
                modal("Shipping method is not available",
                    "The shipping method '" + selected_shipping_method_name + "'\n" +
                    "is not available for your combination of country, weight and products"
                );
            }
            shipping_changed();
            wait_show();
            $.ajax({
                url: '/api/v1/shipping/rate/' + country + '/' + weight,
                complete: () => {
                    wait_hide();
                    promise.resolve();
                },
                success: data => {
                    g_shipping_rates = data;
                    get_shipping_cost($('#shipping').val(), weight);
                },
                error: xhr => {
                    if (xhr.status == 409) {
                        // if input params are wrong we set shipping method to 
                        // "No shipping"
                        $('#shipping').val(NO_SHIPPING_ID);
                        get_shipping_cost(NO_SHIPPING_ID, weight);
                    } else {
                        modal('Something went wrong...', xhr.responseText);
                    }
                }
            });
        },
        error: xhr => {
            modal("Update shipping methods failure", xhr.responseText);
            promise.resolve();
        }
    });
    return promise;
}

function product_code_autocomplete(target) {
    target.autocomplete({
        source: (query, response) => {
            var result = (g_products || []).filter(product =>
                product.value.includes(query.term)
                || (product.label && product.label.includes(query.term))
            );
            response(result);
        },
        // Selected product is set directly as its code may be the same in several vendors
        select: (event, ui) => {
            update_product($(event.target).closest('tr')[0], {...ui.item});
        },
        minLength: 2
    });
    target.on('change', () => get_product(event.target));
}

function load_dictionaries() {
    g_dictionaries_loaded.inc_counter(3);
    get_countries()
        .then(g_dictionaries_loaded.dec_counter);
    init_currencies()
        .then(g_dictionaries_loaded.dec_counter);    
    get_products()
        .then(g_dictionaries_loaded.dec_counter);
}

function product_quantity_change(target) {
    target.on('change', function() { update_item_subtotal($(this).closest('tr')[0]); });
}

async function edit_shipping_params() {
    var shipping_method = g_shipping_methods.filter(i => i.id == parseInt($('#shipping').val()))[0]
    if (!shipping_method) {
        return;
    }
    if (!shipping_method.params[0].value) {
        shipping_method.params.forEach(p => {
            p.value = g_order.params.shipping[p.name];
        });
    }
    modal("Shipping params", '', 'form', shipping_method.params)
        .then(result => {
            if (result) {
                g_order.params.shipping = result;
                shipping_method.params.forEach(p => {
                    p.value = result[p.name];
                });
            }
        });
}

function save_order_draft() {
    submit_changes(null, draft=true);
}

async function update_total_weight(products) {
    var total_weight = 0;
    if (products) {
        total_weight = products.reduce(
            (acc, product) => acc + product[1].weight * product[1].quantity, 0);
    }
    total_weight += await get_attached_orders_weight();
    var box_weight = total_weight == 0 ? 0 : Object.entries(box_weights)
        .sort((a, b) => b[0] - a[0])
        .reduce((acc, box) => total_weight < box[0] ? box[1] : acc, 0);
    if (box_weight) {
        g_box_weight = box_weight;
        $('.box-weight').show();
        $('#box-weight').text(box_weight);
    } else {
        g_box_weight = 0;
        $('.box-weight').hide();
    }
    $('.total-weight').html(total_weight + box_weight);
        
    g_total_weight = total_weight;
    await update_shipping_methods($('#country').val(), total_weight + box_weight);
}

function shipping_changed() {
    get_shipping_cost($('#shipping').val(), g_total_weight);
    var width = 12;
    ///////////// Adding params editin button ///////////////////
    //TODO: Check with Mihwa whether should be optional or mandatory
    var shipping_method = g_shipping_methods.filter(i => i.id == parseInt($('#shipping').val()))[0]
    if (shipping_method.params.length > 0) {
        width -= 1;
        $('#shipping-params').show();
        // if ($('#shipping').val() != g_selected_shipping_method) {
        //     g_order.params.shipping = {};
        //     edit_shipping_params();
        // }
    } else {
        $('#shipping-params').hide();
    }
    /////////////// Adding notification icon ////////////////////
    if ($('#shipping')[0].selectedOptions[0].dataset.notification == 'null') {
        $('#shipping-notification').hide();
    } else {
        width -= 1;
        $('#shipping-notification').show();
        $('#shipping-notification')[0].title = 
            $('#shipping')[0].selectedOptions[0].dataset.notification;
    }
    $('#shipping-method')
        .removeClass('col-10 col-11 col-12')
        .addClass('col-' + width);
    g_selected_shipping_method = $('#shipping').val();
}

function show_shipping_notification() {
    modal("Shipping", $('#shipping')[0].selectedOptions[0].dataset.notification);
}

/**
 * Checks if Stripe payment method is available and returns custom buttons for modal
 * @param {string} orderId - The ID of the newly created order
 * @returns {Promise<Array>} Array of custom button objects
 */
async function getPaymentButtons(orderId) {
    try {
        // Fetch available payment methods
        const response = await $.ajax({
            url: '/api/v1/payment/method',
            method: 'GET',
            dataType: 'json'
        });

        // Check if Stripe is available
        const stripeMethod = response.find(pm => pm.name === 'Stripe' && pm.enabled);

        if (stripeMethod) {
            return [{
                text: 'Pay the order',
                className: 'btn btn-primary',
                dismissModal: false,
                onClick: () => createStripePayment(orderId, stripeMethod)
            }];
        }
    } catch (error) {
        console.error('Error fetching payment methods:', error);
    }

    return [];
}

/**
 * Creates a Stripe payment for the order and opens the payment window
 * @param {string} orderId - The ID of the order to pay
 * @param {Object} paymentMethod - The Stripe payment method object
 */
async function createStripePayment(orderId, paymentMethod) {
    try {
        // Show loading indicator
        wait_show();

        // Fetch order details to get the EUR amount
        const order = await $.ajax({
            url: `/api/v1/order/${orderId}`,
            method: 'GET',
            dataType: 'json'
        });

        // Get the order's total in user currency
        const amountUser = round_up(parseFloat(order.total_user_currency) || 0, 0);

        if (amountUser <= 0) {
            wait_hide();
            modal('Error', 'Order amount must be greater than zero to create a payment.');
            return;
        }

        // Create payment with Stripe in user's currency
        const paymentResponse = await $.ajax({
            url: '/api/v1/payment?comment=from-order',
            method: 'POST',
            dataType: 'json',
            contentType: 'application/json',
            data: JSON.stringify({
                sender_name: order.customer_name,
                currency_code: order.user_currency_code,
                payment_method: { id: paymentMethod.id },
                orders: [orderId],
                amount_sent_original: amountUser
            })
        });

        wait_hide();

        // Check if payment was created successfully
        if (paymentResponse.data && paymentResponse.data.length > 0) {
            const payment = paymentResponse.data[0];

            // If there's an extra action (checkout URL), navigate to it
            if (paymentResponse.extra_action && paymentResponse.extra_action.url) {
                window.location.href = `/payments/${paymentResponse.extra_action.url}`;
            } else if (payment.id) {
                // Fallback: construct the Stripe checkout URL manually
                window.location.href = `/payments/${payment.id}/stripe/checkout`;
            } else {
                modal('Error', 'Payment was created but checkout URL is not available.');
            }
        } else {
            modal('Error', 'Failed to create payment. Please try again.');
        }
    } catch (error) {
        wait_hide();
        console.error('Error creating Stripe payment:', error);

        let errorMessage = 'Failed to create payment. ';
        if (error.responseJSON && error.responseJSON.error) {
            errorMessage += error.responseJSON.error;
        } else if (error.responseText) {
            errorMessage += error.responseText;
        } else {
            errorMessage += 'Please try again.';
        }

        modal('Error', errorMessage);
    }
}

function submit_changes(_sender, draft=false) {
    wait_show();
    $.ajax({
        url: '/api/v1/order' + 
             (((typeof g_order_id !== 'undefined') && ($('#make_copy').val() != 'True')) 
                ? '/' + g_order_id : ''),
        method: 'post',
        dataType: 'json',
        contentType: 'application/json',
        data: JSON.stringify({
            customer_name: $('#name').val(),
            address: $('#address').val(),
            city_eng: $('#city_eng').val(),
            country: $('#country').val(),
            zip: $('#zip').val(),
            shipping: $('#shipping').val(),
            phone: $('#phone').val(),
            email: $('#email').val(),
            comment: $('#comment').val(),
            draft: draft,
            attached_orders: $('#attached_orders').val(),
            create_po: $('#create-po')[0] && $('#create-po')[0].checked,
            suborders: $('div.subcustomer-card').toArray().map(user => ({
                subcustomer: $('.subcustomer-identity', user).val(),
                subcustomer_center_code: $('.subcustomer-center-code', user).val(),
                buyout_date: $('.subcustomer-buyout-date', user).val(),
                seq_num: $('.subcustomer-seq-num', user).val(),
                items: $('.item', user).toArray().map(item => {
                    var code = $('.item-code', item).val();
                    var product = g_cart[item.id];
                    return {
                        item_code: code,
                        // Product chosen for the row unless the code was changed since then
                        product_key: product && strip_code(product_code(product)) == strip_code(code)
                            ? product_key(product)
                            : undefined,
                        quantity: $('input.item-quantity', item).val()
                    };
                })
            })),
            params: g_order.params
        }),
        complete: function() {
            wait_hide();
        },
        success: async function(data, _status, _xhr) {
            if (data.status === 'success') {
                // Check if Stripe is available and show payment button if it is
                const customButtons = await getPaymentButtons(data.order_id);
                modal('Success!', "The request is posted. The request ID is " + data.order_id, 'info', [], customButtons);
                clear_form();
            } else if (data.status === 'updated') {
                modal('Order update', "The request is updated. The request ID is " + data.order_id);
            } else if (data.status === 'warning') {
               modal('Almost good...',
                    "The request is posted. The request ID is " + data.order_id +
                    "\nDuring request creation following issues have occurred:\n" +
                    data.message.join("\n"));
            } else if (data.status === 'error') {
                if (data.message) {
                    modal('Something went wrong...', data.message);
                } else {
                    modal('Failure', "Unknown error has occurred. Contact administrator");
                }
            }
            if (data.redirect) {
                document.location = data.redirect;
            }
        },
        error: xhr => {
            var message;
            if (xhr.status == 500) {
                message = "Unknown error has occurred. Contact administrator"
            } else {
                message = xhr.responseText;
            }
            modal('Failure!', message);
        }
    });
}

/**
 * Updates all grand totals (subtotals + shipping) and items totals 
 * @param {number} shippingCost - shipping cost for chosen country and weight
 */
function update_all_grand_totals(shippingCost) {
    update_shipping_cost(shippingCost)
    update_grand_totals();
    update_item_total();
    update_subcustomer_totals();
}

/**
 * Updates all totals (item, subcustomer, grand total)
 */
async function update_all_totals() {
    await update_grand_subtotal();
}

/**
 * Updates grand totals of the cart
 */
function update_grand_totals() {
    $('#totalGrandTotalKRW').html(fmtCurr(base_country).format(round_up(
        ($('#totalItemsCostKRW').data('value') || 0)
        + ($('#totalShippingCostKRW').data('value') || 0)
        + SERVICE_FEE, 2)));
    if (USER_CURRENCY_CODE) {
        const fmtUser = new Intl.NumberFormat(navigator.language,
            { style: 'currency', currency: USER_CURRENCY_CODE });
        $('#totalGrandTotalUser').html(fmtUser.format(round_up(
            ($('#totalItemsCostUser').data('value') || 0)
            + ($('#totalShippingCostUser').data('value') || 0)
            + SERVICE_FEE * (currencyRates[USER_CURRENCY_CODE] || 0), 2)));
    }
}

async function update_item_subtotal(item, batch_load=false) {
    if (g_cart[item.id]) {
        g_cart[item.id].user = '';
        g_cart[item.id].quantity = /^\d+$/.test($('input.item-quantity', item).val())
            ? parseInt($('input.item-quantity', item).val()) : 0;
        g_cart[item.id].costKRW = g_cart[item.id].price * g_cart[item.id].quantity;
        $('td.cost-krw', item).html(fmtCurr(base_country).format(g_cart[item.id].costKRW));
        $('td.total-item-weight', item).html(g_cart[item.id].weight * g_cart[item.id].quantity);
        $('td.total-points', item).html(g_cart[item.id].points * g_cart[item.id].quantity);
    } else {
        $('.cost-krw', item).html('');
        $('.total-item-weight', item).html('');
        $('.total-points', item).html('');
    }

    await update_subcustomer_local_shipping(item, batch_load);
}

function update_item_total() {
    $('.total-krw').each(function() {
        var item_id = $(this).parent().attr('id');
        if (g_cart[item_id]) {
            g_cart[item_id].totalKRW = g_cart[item_id].costKRW + g_cart[item_id].shippingCostKRW;
            $(this).html(fmtCurr(base_country).format(g_cart[item_id].totalKRW));
        } else {
            $(this).html('');
        }
    });
    $('.total-user').each(function() {
        if (g_cart[$(this).parent().attr('id')]) {
            $(this).html(round_up(g_cart[$(this).parent().attr('id')].totalKRW * (currencyRates[USER_CURRENCY_CODE] || 0), 2));
        } else {
            $(this).html('');
        }
    });
}

/**
 * Updates shipping cost in total and distribute one for each ordered item proportionally
 * @param {number} cost - total shipping cost
 */
function update_shipping_cost(cost) {
    $('#totalShippingCostKRW').data('value', cost).html(fmtCurr(base_country).format(cost));
    const shippingUser = round_up(cost * (currencyRates[USER_CURRENCY_CODE] || 0), 2);
    if (USER_CURRENCY_CODE) {
        const fmtUser = new Intl.NumberFormat(navigator.language,
            { style: 'currency', currency: USER_CURRENCY_CODE });
        $('#totalShippingCostUser').data('value', shippingUser).html(fmtUser.format(shippingUser));
    }

    update_grand_totals();
    distribute_shipping_cost(cost);
}

function distribute_shipping_cost(cost) {
    // Distribute shipping cost among items
    let user_products = Object.entries(g_cart);
    let total_weight = user_products.reduce(
        (acc, product) => acc + product[1].weight * product[1].quantity, 0);
    for (product in g_cart) {
        if (total_weight === 0) {
            g_cart[product].shippingCostKRW = cost / user_products.length;
        } else {
            g_cart[product].shippingCostKRW = 
                round_up(cost / total_weight * g_cart[product].weight * g_cart[product].quantity, 0);
        }
    }
    $('.shipping-cost-krw').each(function() {
        if (g_cart[$(this).parent().attr('id')]) {
            $(this).html(fmtCurr(base_country).format(g_cart[$(this).parent().attr('id')].shippingCostKRW));
        } else {
            $(this).html('');
        }
    });
    update_item_total();
    update_subcustomer_totals();
}

async function update_subcustomer_local_shipping(node, batch_load=false) {
    var subcustomer_card = $(node).closest('.subcustomer-card');
    var subcustomer_total = $('.subcustomer-total', subcustomer_card)[0];
    var userId = parseInt(subcustomer_total.id.substr(14));
    var userProducts = Object.entries(g_cart)
        .filter(product => product[0].startsWith('userItems' + userId))
        .map(product => product[1]);
    var total_local_package_amount = userProducts
        .filter(product => !product.separate_shipping)
        .reduce((acc, product) => acc + product.price * product.quantity, 0);
    var local_shipping = 0;
    if (total_local_package_amount < FREE_LOCAL_SHIPPING_THRESHOLD) {
        $('.local-shipping', $(subcustomer_total)).html(
            "(Local: " + fmtCurr(base_country).format(LOCAL_SHIPPING_COST) + ')');
        local_shipping = LOCAL_SHIPPING_COST;
    } else {
        $('.local-shipping', $(subcustomer_total)).html("");
        local_shipping = 0;
    }
    update_total_local_shipping();
    if (!batch_load) {
        await update_grand_subtotal();
    }
    // await update_all_totals();
}

function update_total_local_shipping() {
    var local_shipping_fees = $('.local-shipping').text()
        .replace(/\D/g, '').match(RegExp(LOCAL_SHIPPING_COST, 'g'));
    g_total_local_shipping = local_shipping_fees 
        ? local_shipping_fees.reduce((acc, cost) => acc + parseInt(cost), 0)
        : 0;
}

/**
 * Update subtotal for single customer
 * @param {jQuery} target - div#userItems*
 */
function update_subcustomer_totals() { 
    $('.subcustomer-total').each(function() {
        var userId = parseInt(this.id.substr(14));
        var userProducts = Object.entries(g_cart)
            .filter(product => product[0].startsWith('userItems' + userId + '_'))
            .map(product => product[1]);
        var local_shipping_text = $('.local-shipping', $(this)).text()
            .match(RegExp(LOCAL_SHIPPING_COST), 'g');
        var local_shipping = local_shipping_text
            ? parseInt(local_shipping_text[0])
            : 0;
        $('#subtotalCostKRW', $(this)).html(fmtCurr(base_country).format(
            userProducts.reduce((acc, product) => acc + product.costKRW, 0)));
        $('#subtotalWeight', $(this)).html(
            userProducts.reduce((acc, product) =>
                acc + product.weight * product.quantity, 0));
        $('#subtotalShippingCostKRW', $(this)).html(fmtCurr(base_country).format(
            userProducts.reduce((acc, product) => acc + product.shippingCostKRW, local_shipping)));
        $('#subtotalTotalKRW', $(this)).html(fmtCurr(base_country).format(
            userProducts.reduce((acc, product) => acc + product.totalKRW, local_shipping)));
        $('#subtotalTotalUser', $(this)).html(
            round_up(userProducts.reduce((acc, product) =>
                acc + product.totalKRW, local_shipping) * (currencyRates[USER_CURRENCY_CODE] || 0), 2));
        $('#subtotalTotalPoints', $(this)).html(
            userProducts.reduce((acc, product) => 
                acc + product.points * product.quantity, 0));
    });
}

async function update_grand_subtotal() {
    var user_products = Object.entries(g_cart);
    subtotal_base = user_products.reduce((acc, product) => acc + product[1].costKRW, 0);
    var total_with_local_shipping_krw = subtotal_base + g_total_local_shipping;
    $('#totalItemsCostKRW').data('value', total_with_local_shipping_krw).html(fmtCurr(base_country).format(total_with_local_shipping_krw));
    const itemsUser = round_up(total_with_local_shipping_krw * (currencyRates[USER_CURRENCY_CODE] || 0), 2);
    if (USER_CURRENCY_CODE) {
        const fmtUser = new Intl.NumberFormat(navigator.language,
            { style: 'currency', currency: USER_CURRENCY_CODE });
        $('#totalItemsCostUser').data('value', itemsUser).html(fmtUser.format(itemsUser));
    }

    await update_total_weight(user_products);
}

/**
 * Cancels the running request of the given kind for the subcustomer field.
 * Its callbacks check whether they belong to the latest request
 * (is_latest_subcustomer_request()) so they don't act after being cancelled.
 */
function cancel_subcustomer_request(input, kind) {
    const xhr = $(input).data(kind);
    if (xhr) {
        $(input).removeData(kind);
        xhr.abort();
    }
}

function is_latest_subcustomer_request(input, kind, xhr) {
    return $(input).data(kind) === xhr;
}

/**
 * Checks the subcustomer when the field is left with a new value:
 * validates the credentials (if enabled) and looks up the center code.
 * A running check of the field is cancelled.
 */
function validate_subcustomer(sender) {
    const kind = 'validationRequest';
    cancel_subcustomer_request(sender, kind);
    $(sender).removeClass('is-valid').removeClass('is-invalid');
    $(sender).next().hide();
    getCenterCode(sender);
    if (!sender.value.trim() || !parseInt($('#check_subcustomers').val())) {
        return;
    }
    $(sender).next().show();
    const xhr = $.ajax({
        url: '/api/v1/order/subcustomer/validate',
        method: 'post',
        dataType: 'json',
        contentType: 'application/json',
        data: JSON.stringify({subcustomer: sender.value}),
        success: data => {
            if (!is_latest_subcustomer_request(sender, kind, xhr)) {
                return;
            }
            if (data.result) {
                if (data.result == 'success') {
                    $(sender).addClass('is-valid');
                } else if (data.result === 'failure') {
                    modal(
                        'Subcustomer verification',
                        "Couldn't verify the subcustomer's credenticals. \n" +
                        "Problem subcustomer is: \n" + sender.value + "\n" +
                        data.message
                    );
                    $(sender).addClass('is-invalid');
                }
            }
        },
        complete: () => {
            if (is_latest_subcustomer_request(sender, kind, xhr)) {
                $(sender).removeData(kind);
                $(sender).next().hide();
            }
        }
    });
    $(sender).data(kind, xhr);
}

function getCenterCode(identity) {
    const kind = 'centerCodeRequest';
    const centerCodeInput = $('.subcustomer-center-code', $(identity).closest('.subcustomer-card'));
    cancel_subcustomer_request(identity, kind);
    centerCodeInput
        .val('')
        .prop('disabled', false)
        .removeClass('is-valid')
        .removeClass('is-invalid')
        .next().hide();
    if (!identity.value.trim()) {
        return;
    }
    centerCodeInput.next().show();
    const xhr = $.ajax({
        url: `/api/v1/order/subcustomer/center_code`,
        method: 'post',
        dataType: 'json',
        contentType: 'application/json',
        data: JSON.stringify({subcustomer: identity.value}),
        success: data => {
            if (!is_latest_subcustomer_request(identity, kind, xhr)) {
                return;
            }
            if (data && data.center_code) {
                centerCodeInput
                    .val(data.center_code)
                    .prop('disabled', true)
                    .addClass('is-valid');
            } else {
                centerCodeInput.addClass('is-invalid');
            }
        },
        error: () => {
            if (is_latest_subcustomer_request(identity, kind, xhr)) {
                centerCodeInput.addClass('is-invalid');
            }
        },
        complete: () => {
            if (is_latest_subcustomer_request(identity, kind, xhr)) {
                $(identity).removeData(kind);
                centerCodeInput.next().hide();
            }
        }
    });
    $(identity).data(kind, xhr);
}
