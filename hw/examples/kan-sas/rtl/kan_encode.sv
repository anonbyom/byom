package encode_shape;
    localparam int unsigned BITS    = nm_shape::N * ($clog2(nm_shape::M) + 8);
    localparam int unsigned LATENCY = 2;
endpackage : encode_shape

module a_encode #(
    parameter int unsigned A_BITS = 8
) (
    input  logic                          clk,
    input  logic [A_BITS-1:0]             code,
    input  logic [1:0]                    mode,
    output logic [encode_shape::BITS-1:0] value
);
    localparam string       ARITH_ENCODER_KIND = "bspline";
    localparam int unsigned ARITH_ENCODER_G    = bspline_format::G;
    localparam int unsigned ARITH_ENCODER_P    = bspline_format::P;
    localparam string ARITH_MODES_0 = "bspline";
    localparam string ARITH_MODES_1 = "dense";

    if (nm_shape::M != bspline_format::G + bspline_format::P ||
        nm_shape::N != (nm_shape::FIXED ? nm_shape::M : bspline_format::P + 1)) begin : gen_bad_shape
        $fatal(1, "a_encode: N %0d of M %0d does not match G %0d, P %0d", nm_shape::N, nm_shape::M,
               bspline_format::G, bspline_format::P);
    end
    bspline_unit #(
        .G     (bspline_format::G),
        .P     (bspline_format::P),
        .FIXED (nm_shape::FIXED)
    ) u_bspline (
        .clk,
        .x     (code[7:0]),
        .dense (mode[0]),
        .pairs (value)
    );
endmodule : a_encode
