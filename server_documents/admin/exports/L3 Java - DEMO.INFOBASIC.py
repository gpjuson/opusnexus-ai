package com.temenos.t24.components.routines;

import com.temenos.t24.business.types.EB.SystemTables;

/**
 * @class HelloWorldRoutine
 * @package com.temenos.t24.components.routines
 * @author Administrator
 * @date 2026-11-15 04:05:06
 * @description This routine replicates the functionality of the InfoBasic program HELLO.WORLD.
 *              It prints a greeting message to the T24 system log,
 *              demonstrating the conversion of a simple InfoBasic PRINT statement
 *              to an L3 Java routine using standard T24 logging mechanisms.
 *              This class is designed to be invoked as a static method from T24 via CALLJ.
 */
public class HelloWorldRoutine {

    /**
     * Executes the HELLO.WORLD routine, printing a greeting message to the T24 system log.
     * In InfoBasic, the 'PRINT' statement directly outputs to the console or job output.
     * In L3 Java for Temenos Transact, such output for routines is typically directed
     * to the system logs via EB.SystemTables.log() to adhere to
     * enterprise logging standards and ensure visibility within the T24 environment.
     *
     * @param args Optional arguments that could be passed to the routine. For this simple program,
     *             no arguments are expected or processed. The array allows for flexibility
     *             if the InfoBasic program were to be extended to take arguments.
     * @return void This method does not return an explicit value, signifying that its primary
     *              purpose is to perform an action (logging the message).
     * @throws Exception If an unexpected error occurs during the logging process,
     *                   indicating a failure in the routine's execution.
     */
    public static void execute(final String... args) throws Exception {
        try {
            // Translate the InfoBasic 'PRINT' statement to T24's standard logging mechanism.
            // This ensures the message is captured within the T24 application logs
            // and can be viewed via the standard T24 log viewers.
            SystemTables.log("HELLO WORLD! HOW ARE YOU?");
        } catch (Exception e) {
            // Defensive programming: Catch any exceptions that might occur during the logging process.
            // While SystemTables.log is generally robust, it's good practice to wrap it.
            // Log the error using the same system log, providing details.
            SystemTables.log("ERROR in HelloWorldRoutine: Failed to log primary message. Details: " + e.getMessage());
            // Re-throw the exception to indicate a failure in the routine's execution.
            // This allows the calling T24 process to handle the routine failure appropriately.
            throw new Exception("HelloWorldRoutine execution failed due to an internal logging error.", e);
        }
        // The InfoBasic 'RETURN' statement simply signifies the end of the program's execution.
        // For a 'void' method in Java, reaching the end of the method body implies
        // successful completion of the routine's intended logic.
    }
}