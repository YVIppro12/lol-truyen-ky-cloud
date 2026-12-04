<?php
/**
 * PHP 8.x mysqli polyfill for legacy mysql_* extension used by TTYXServer/wwwroot/loginproxy & servergm.
 * Returns integer link handles so legacy string concatenation ("conn: " . $conn0) works cleanly.
 */
if (!function_exists('mysql_connect')) {
    $GLOBALS['__mysql_compat_links'] = array();
    $GLOBALS['__mysql_compat_seq'] = 0;
    $GLOBALS['__mysql_compat_last'] = 0;

    function mysql_connect($server = '127.0.0.1', $username = 'root', $password = '', $new_link = false, $client_flags = 0) {
        $host = $server;
        $port = 3306;
        if (strpos($host, ':') !== false) {
            list($h, $p) = explode(':', $host, 2);
            $host = $h;
            $port = (int)$p;
        }
        mysqli_report(MYSQLI_REPORT_OFF);
        $link = @mysqli_connect($host, $username, $password, '', $port);
        if (!$link) {
            return false;
        }
        $id = ++$GLOBALS['__mysql_compat_seq'];
        $GLOBALS['__mysql_compat_links'][$id] = $link;
        $GLOBALS['__mysql_compat_last'] = $id;
        return $id;
    }

    function mysql_pconnect($server = '127.0.0.1', $username = 'root', $password = '') {
        return mysql_connect($server, $username, $password);
    }

    function __mysql_resolve_link($link_identifier = null) {
        if ($link_identifier instanceof mysqli) {
            return $link_identifier;
        }
        if (is_int($link_identifier) || (is_string($link_identifier) && is_numeric($link_identifier))) {
            $id = (int)$link_identifier;
            return isset($GLOBALS['__mysql_compat_links'][$id]) ? $GLOBALS['__mysql_compat_links'][$id] : null;
        }
        $last = $GLOBALS['__mysql_compat_last'];
        return ($last > 0 && isset($GLOBALS['__mysql_compat_links'][$last])) ? $GLOBALS['__mysql_compat_links'][$last] : null;
    }

    function mysql_select_db($database_name, $link_identifier = null) {
        $link = __mysql_resolve_link($link_identifier);
        return $link ? @mysqli_select_db($link, $database_name) : false;
    }

    function mysql_query($query, $link_identifier = null) {
        $link = __mysql_resolve_link($link_identifier);
        return $link ? @mysqli_query($link, $query) : false;
    }

    function mysql_num_rows($result) {
        return ($result instanceof mysqli_result) ? @mysqli_num_rows($result) : 0;
    }

    function mysql_fetch_assoc($result) {
        return ($result instanceof mysqli_result) ? @mysqli_fetch_assoc($result) : false;
    }

    if (!defined('MYSQL_ASSOC')) define('MYSQL_ASSOC', MYSQLI_ASSOC);
    if (!defined('MYSQL_NUM')) define('MYSQL_NUM', MYSQLI_NUM);
    if (!defined('MYSQL_BOTH')) define('MYSQL_BOTH', MYSQLI_BOTH);

    function mysql_fetch_array($result, $result_type = MYSQL_BOTH) {
        return ($result instanceof mysqli_result) ? @mysqli_fetch_array($result, $result_type) : false;
    }

    function mysql_fetch_row($result) {
        return ($result instanceof mysqli_result) ? @mysqli_fetch_row($result) : false;
    }

    function mysql_fetch_object($result) {
        return ($result instanceof mysqli_result) ? @mysqli_fetch_object($result) : false;
    }

    function mysql_real_escape_string($unescaped_string, $link_identifier = null) {
        $link = __mysql_resolve_link($link_identifier);
        return $link ? @mysqli_real_escape_string($link, (string)$unescaped_string) : addslashes((string)$unescaped_string);
    }

    function mysql_set_charset($charset, $link_identifier = null) {
        $link = __mysql_resolve_link($link_identifier);
        return $link ? @mysqli_set_charset($link, $charset) : false;
    }

    function mysql_error($link_identifier = null) {
        $link = __mysql_resolve_link($link_identifier);
        return $link ? @mysqli_error($link) : '';
    }

    function mysql_errno($link_identifier = null) {
        $link = __mysql_resolve_link($link_identifier);
        return $link ? @mysqli_errno($link) : 0;
    }

    function mysql_insert_id($link_identifier = null) {
        $link = __mysql_resolve_link($link_identifier);
        return $link ? @mysqli_insert_id($link) : 0;
    }

    function mysql_affected_rows($link_identifier = null) {
        $link = __mysql_resolve_link($link_identifier);
        return $link ? @mysqli_affected_rows($link) : -1;
    }

    function mysql_free_result($result) {
        if ($result instanceof mysqli_result) {
            @mysqli_free_result($result);
            return true;
        }
        return false;
    }

    function mysql_close($link_identifier = null) {
        $id = null;
        if (is_int($link_identifier) || (is_string($link_identifier) && is_numeric($link_identifier))) {
            $id = (int)$link_identifier;
        } elseif ($link_identifier === null) {
            $id = $GLOBALS['__mysql_compat_last'];
        }
        $link = __mysql_resolve_link($link_identifier);
        if ($link) {
            @mysqli_close($link);
            if ($id !== null && isset($GLOBALS['__mysql_compat_links'][$id])) {
                unset($GLOBALS['__mysql_compat_links'][$id]);
                if ($GLOBALS['__mysql_compat_last'] === $id) {
                    $GLOBALS['__mysql_compat_last'] = 0;
                }
            }
            return true;
        }
        return false;
    }
}
?>
